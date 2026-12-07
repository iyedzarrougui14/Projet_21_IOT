"""
Capteur HC-SR04 (Arduino Uno) + ESP32-CAM + Gemini.
- Appuie sur ENTREE : photo -> Gemini -> description vocale + distance
- N'annonce un objet que s'il CHANGE (pas de repetition)
- Si du texte est visible (francais / arabe / anglais) : il est lu a voix haute
Ctrl+C pour quitter.

Installation : pip install requests opencv-python gTTS pygame numpy google-genai pyserial langdetect
Cle API : PowerShell -> $env:GEMINI_API_KEY="ta_cle"
"""
import json
import os
import re
import time
import tempfile

import cv2
import numpy as np
import pygame
import requests
import serial
from gtts import gTTS
from google import genai
from google.genai import types

# ---------- A MODIFIER ----------
CAM_IP = "192.168.113.222"
SERIAL_PORT = "COM4"   # port de l'Arduino Uno (Arduino IDE > Outils > Port)
BAUD = 9600
TRIGGER_CM = 80        # se declenche si un objet est plus proche que ca
MIN_CM = 3             # ignore les valeurs absurdes (trop proches)
COOLDOWN_S = 6         # pause minimale entre deux analyses
REPEAT_S = 30          # redit le meme objet seulement apres ce delai
FORGET_S = 5           # objet parti depuis X s -> on l'annoncera de nouveau
FRAME_SIZE = 13        # 13 = UXGA 1600x1200 (texte), 10 = XGA 1024x768 (plus rapide)
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
TTS_LANG = "fr"        # langue par defaut de la voix
# --------------------------------

PROMPT = (
    "Tu es les yeux d'une personne. Analyse la photo et reponds en JSON avec "
    "exactement ces champs :\n"
    '- "objet" : nom tres court de l\'objet principal, au singulier, sans '
    'article, en minuscules (ex: "homme", "smartphone", "feuille"). '
    '"rien" si rien de net.\n'
    '- "phrase" : UNE phrase courte en francais qui decrit l\'objet principal '
    '(ex: "Je vois une main"). Pas de symboles.\n'
    '- "texte" : tout le texte lisible sur la photo, transcrit tel quel '
    "(francais, arabe ou anglais, sans traduire). Chaine vide s'il n'y a pas "
    "de texte lisible."
)

# regroupe les variantes pour eviter "homme" puis "personne"
SAME = {"homme": "personne", "femme": "personne", "garçon": "personne",
        "fille": "personne", "enfant": "personne", "visage": "personne",
        "main": "main", "mains": "main"}

ser = None

DISTANCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "distance.txt")


def get_distance():
    """Lit la derniere distance (cm) ecrite par button_launcher.py."""
    if not os.path.exists(DISTANCE_FILE):
        raise RuntimeError("distance.txt introuvable")
    with open(DISTANCE_FILE, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    if not raw:
        return -1.0
    return float(raw)


def capture():
    requests.get(f"http://{CAM_IP}/control?var=framesize&val={FRAME_SIZE}", timeout=10)
    requests.get(f"http://{CAM_IP}/control?var=quality&val=10", timeout=10)
    time.sleep(0.6)
    requests.get(f"http://{CAM_IP}/capture", timeout=10)  # image jetee
    time.sleep(0.2)
    r = requests.get(f"http://{CAM_IP}/capture", timeout=10)
    r.raise_for_status()
    return cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)


def analyze(img):
    """Un seul appel Gemini : objet + phrase + texte lisible."""
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    client = genai.Client(api_key=GEMINI_API_KEY)
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[types.Part.from_bytes(data=buf.tobytes(),
                                        mime_type="image/jpeg"), PROMPT],
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    try:
        data = json.loads(resp.text)
    except Exception:
        data = {"objet": "rien", "phrase": (resp.text or "").strip(), "texte": ""}
    label = str(data.get("objet", "rien")).strip().lower() or "rien"
    return {
        "objet": SAME.get(label, label),
        "phrase": re.sub(r"[^\w\s,.'’-]", " ", str(data.get("phrase", ""))).strip(" ."),
        "texte": str(data.get("texte", "") or "").strip(),
    }


# ---------------- voix ----------------
def clean_for_speech(text):
    """Nettoie le texte uniquement pour la voix (enleve *, #, puces...)."""
    lines = []
    for line in text.splitlines():
        line = re.sub(r"[^\w\s,.;:!?'’%/-]", " ", line, flags=re.UNICODE)
        line = line.replace("_", " ")
        line = re.sub(r"(?<!\w)[-/]+(?!\w)", " ", line)
        line = re.sub(r"\s+", " ", line).strip(" -")
        if line:
            lines.append(line.rstrip(".,;:"))
    return ". ".join(lines)


def detect_lang(line):
    letters = [c for c in line if c.isalpha()]
    if not letters:
        return TTS_LANG
    arabic = sum(1 for c in letters if "\u0600" <= c <= "\u06FF")
    if arabic / len(letters) > 0.3:
        return "ar"
    try:
        from langdetect import DetectorFactory, detect
        DetectorFactory.seed = 0
        lang = detect(line)
        return lang if lang in ("fr", "en") else TTS_LANG
    except Exception:
        return TTS_LANG


def speak(text, lang=None):
    path = os.path.join(tempfile.gettempdir(), "object_voice.mp3")
    gTTS(text=text, lang=lang or TTS_LANG).save(path)
    pygame.mixer.init()
    pygame.mixer.music.load(path)
    pygame.mixer.music.play()
    while pygame.mixer.music.get_busy():
        time.sleep(0.1)
    pygame.mixer.quit()


def speak_auto(text):
    """Lit chaque groupe de lignes dans sa langue (ar / fr / en)."""
    groups = []
    for line in text.splitlines():
        spoken = clean_for_speech(line)
        if len(spoken) < 2:
            continue
        lang = detect_lang(spoken)
        if groups and groups[-1][0] == lang:
            groups[-1][1].append(spoken)
        else:
            groups.append([lang, [spoken]])
    for lang, lines in groups:
        speak(". ".join(lines), lang)


# ---------------- boucle principale ----------------
def in_range(d):
    return MIN_CM <= d <= TRIGGER_CM


def main():
    global ser
    if not GEMINI_API_KEY:
        print("Definis d'abord la cle : $env:GEMINI_API_KEY=\"ta_cle\"")
        return
    try:
        ser = serial.Serial(SERIAL_PORT, BAUD, timeout=2)
    except Exception as e:
        print(f"Impossible d'ouvrir {SERIAL_PORT} (moniteur serie Arduino "
              f"ouvert ? mauvais port ?) :", e)
        return
    time.sleep(2)  # l'Arduino redemarre a l'ouverture du port
    print("Appuie sur ENTREE pour capturer et analyser. Ctrl+C pour quitter.")

    last_seen = time.time()
    last_label = None
    last_announce = 0
    last_text = ""

    while True:
        input("\n[ENTREE] pour capturer...")

        try:
            d = get_distance()
        except Exception as e:
            print("Capteur injoignable :", e)
            d = -1.0

        if in_range(d):
            last_seen = time.time()
        elif time.time() - last_seen > FORGET_S:
            last_label, last_text = None, ""

        print(f"Distance : {d:.0f} cm" if d > 0 else "Distance : indisponible")
        try:
            img = capture()
            cv2.imwrite("object.jpg", img)
            info = analyze(img)
            label, phrase, texte = info["objet"], info["phrase"], info["texte"]
            print(f"Objet : {label} | Texte : {texte or '-'}")

            # 1) objet : seulement s'il a change (ou apres REPEAT_S)
            if label != last_label or time.time() - last_announce > REPEAT_S:
                sentence = phrase or "Je ne distingue rien"
                if d > 0:
                    speak(f"{sentence}. À environ {round(d)} centimètres.")
                else:
                    speak(sentence)
                last_announce = time.time()
            else:
                print("(meme objet : silence)")
            last_label = label

            # 2) texte : lu s'il y en a et s'il est nouveau
            if len(texte) >= 3 and texte != last_text:
                speak("Je lis le texte.", "fr")
                speak_auto(texte)
                last_text = texte
        except Exception as e:
            print("Erreur :", e)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nArret.")