"""
Description detaillee de la scene : ESP32-CAM + Gemini + voix.

  ENTREE      : photo -> description detaillee lue a voix haute
  r + ENTREE  : repete la derniere description
  q + ENTREE  : quitter

Installation :
  pip install requests opencv-python gTTS pygame numpy google-genai langdetect

Cle API (ne jamais l'ecrire dans le code) :
  PowerShell -> $env:GEMINI_API_KEY="ta_cle"
"""
import os
import re
import tempfile
import time

import cv2
import numpy as np
import pygame
import requests
from gtts import gTTS
from google import genai
from google.genai import types

# ---------- A MODIFIER ----------
CAM_IP = "192.168.113.222"      # IP affichee dans le moniteur serie de l'ESP32-CAM
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

# Distance du capteur HC-SR04 (ecrite par button_launcher.py), annoncee a la fin
USE_DISTANCE = True
DISTANCE_MAX_AGE_S = 10         # distance.txt plus vieux que ca = ignore (None = pas de test)
MIN_CM = 3
MAX_CM = 400

# Reglages envoyes a l'ESP32-CAM avant chaque photo (/control?var=...&val=...)
FRAME_SIZE = 13                 # 13 = UXGA 1600x1200, 10 = XGA 1024x768 (plus rapide)
JPEG_QUALITY = 10
LED_INTENSITY = 80              # flash pendant /capture : 0 = eteint, 255 = max

TTS_LANG = "fr"
# --------------------------------

CAM_SETTINGS = {
    "framesize": FRAME_SIZE,
    "quality": JPEG_QUALITY,
    "brightness": 1,            # memes valeurs que dans le firmware
    "contrast": 1,
    "ae_level": 1,
    "led_intensity": LED_INTENSITY,
}

PROMPT = (
    "Tu es les yeux d'une personne qui ne voit pas. Decris la scene de cette "
    "photo en francais, de facon detaillee mais claire, comme si tu parlais a "
    "voix haute. Dans cet ordre :\n"
    "1. Vue d'ensemble : le lieu (interieur ou exterieur, type de piece ou "
    "d'endroit) et l'ambiance (luminosite).\n"
    "2. Les personnes : combien, ou elles sont, ce qu'elles font, "
    "vetements et expression si visibles.\n"
    "3. Les objets importants, avec leur position (a gauche, a droite, "
    "devant, au fond, en haut, en bas), leur couleur et leur taille approximative.\n"
    "4. Tout texte lisible (panneau, ecran, etiquette), transcrit tel quel "
    "dans sa langue (francais, arabe ou anglais), sans le traduire.\n"
    "5. Les obstacles ou dangers eventuels pour une personne qui marche "
    "(marche, mur, objet au sol, vehicule, porte vitree...).\n"
    "Regles : phrases courtes, sans listes, sans symboles, sans markdown, sans "
    "emoji. Ne dis rien des elements invisibles : n'invente jamais. Si la "
    "photo est floue ou trop sombre, dis-le au debut. Maximum 10 phrases."
)

DISTANCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "distance.txt")
NUMBER_RE = re.compile(r"-?\d+(?:[.,]\d+)?")

_client = None


# ---------------- distance ----------------
def get_distance():
    """Distance (cm) ecrite par button_launcher.py, ou -1 si indisponible."""
    try:
        if not os.path.exists(DISTANCE_FILE):
            return -1.0
        if DISTANCE_MAX_AGE_S is not None:
            if time.time() - os.path.getmtime(DISTANCE_FILE) > DISTANCE_MAX_AGE_S:
                return -1.0
        with open(DISTANCE_FILE, "r", encoding="utf-8") as f:
            m = NUMBER_RE.search(f.read())
        d = float(m.group().replace(",", ".")) if m else -1.0
        return d if MIN_CM <= d <= MAX_CM else -1.0
    except Exception:
        return -1.0


# ---------------- camera ----------------
def cam_set(var, val):
    # une erreur reseau remonte (camera injoignable) ; une variable non
    # supportee est simplement signalee
    r = requests.get(f"http://{CAM_IP}/control",
                     params={"var": var, "val": val}, timeout=5)
    if r.status_code != 200:
        print(f"(reglage camera '{var}' refuse : HTTP {r.status_code})")


def capture():
    for var, val in CAM_SETTINGS.items():
        cam_set(var, val)
    time.sleep(0.8)
    for _ in range(2):  # images jetees : resolution et exposition se stabilisent
        requests.get(f"http://{CAM_IP}/capture", timeout=10)
        time.sleep(0.3)
    r = requests.get(f"http://{CAM_IP}/capture", timeout=10)
    r.raise_for_status()
    img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("image invalide recue de l'ESP32-CAM")
    return img


# ---------------- Gemini ----------------
def describe(img):
    global _client
    if _client is None:
        _client = genai.Client(api_key=GEMINI_API_KEY)
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    resp = _client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[types.Part.from_bytes(data=buf.tobytes(),
                                        mime_type="image/jpeg"), PROMPT],
    )
    return (resp.text or "").strip()


# ---------------- voix ----------------
def clean_for_speech(text):
    """Enleve *, #, puces... (l'affichage reste intact)."""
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
    arabic = sum(1 for c in letters if "؀" <= c <= "ۿ")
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
    path = os.path.join(tempfile.gettempdir(), "scene_voice.mp3")
    gTTS(text=text, lang=lang or TTS_LANG).save(path)
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    pygame.mixer.music.load(path)
    pygame.mixer.music.play()
    while pygame.mixer.music.get_busy():
        time.sleep(0.1)
    pygame.mixer.music.unload()  # libere le fichier (Windows)


def split_sentences(text):
    """Decoupe en phrases : la voix demarre plus vite et gTTS reste fiable."""
    parts = re.split(r"(?<=[.!?؟])\s+|\n+", text)
    return [p for p in (clean_for_speech(p) for p in parts) if len(p) >= 2]


def speak_auto(text):
    """Lit la description phrase par phrase, chaque groupe dans sa langue."""
    groups = []
    for sentence in split_sentences(text):
        lang = detect_lang(sentence)
        if groups and groups[-1][0] == lang and len(groups[-1][1]) < 3:
            groups[-1][1].append(sentence)
        else:
            groups.append([lang, [sentence]])
    for lang, sentences in groups:
        speak(". ".join(sentences), lang)


# ---------------- boucle principale ----------------
def main():
    if not GEMINI_API_KEY:
        print('Definis d\'abord la cle : $env:GEMINI_API_KEY="ta_cle"')
        return
    print("Entree = decrire la scene | r + Entree = repeter | q + Entree = quitter")
    last = ""
    while True:
        cmd = input("\n> ").strip().lower()
        if cmd == "q":
            break
        if cmd == "r":
            if last:
                speak_auto(last)
            else:
                print("(rien a repeter)")
            continue

        d = get_distance() if USE_DISTANCE else -1.0
        try:
            img = capture()
            cv2.imwrite("scene.jpg", img)
            speak("Analyse en cours.", "fr")
            text = describe(img)
        except Exception as e:
            print("Erreur :", e)
            continue

        if not text:
            print("(description vide)")
            continue
        if d > 0:
            text += f"\nLe plus proche obstacle est à environ {round(d)} centimètres."

        last = text
        print("\n--- Description ---")
        print(text)
        print("-------------------")
        try:
            speak_auto(text)
        except Exception as e:
            print("Erreur voix (internet requis pour gTTS) :", e)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nArret.")