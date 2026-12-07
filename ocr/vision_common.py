"""
vision_common.py : fonctions partagees par les nouveaux scripts
(visual_qa, currency_meds_reader, face_identifier, emergency_logger).

Contient :
  - camera ESP32-CAM (capture), distance HC-SR04 (distance.txt)
  - appel Gemini (image + audio, sortie JSON)
  - journal des detections (history.json)
  - VOIX AVEC SECOURS HORS-LIGNE : gTTS -> Piper (optionnel) -> pyttsx3

Installation :
  pip install requests opencv-python gTTS pygame numpy google-genai langdetect pyttsx3
  (Piper est optionnel : voir PIPER_MODELS plus bas)

Cle API (ne jamais l'ecrire dans le code) :
  PowerShell -> $env:GEMINI_API_KEY="ta_cle"
"""
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import cv2
import numpy as np
import requests

# ---------- A MODIFIER ----------
CAM_IP = "192.168.113.222"
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

FRAME_SIZE = 13                 # 13 = UXGA 1600x1200, 10 = XGA (plus rapide)
JPEG_QUALITY = 10
LED_INTENSITY = 80

DISTANCE_MAX_AGE_S = 10         # distance.txt plus vieux = ignore
MIN_CM = 3
MAX_CM = 400

TTS_LANG = "fr"
HISTORY_SIZE = 20               # nombre d'evenements gardes dans history.json

# Piper (optionnel, voix neuronale locale). Laisse vide pour utiliser pyttsx3.
# Exemple : {"fr": r"C:\piper\fr_FR-siwis-medium.onnx"}
PIPER_EXE = "piper"
PIPER_MODELS = {}
# --------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DISTANCE_FILE = os.path.join(BASE_DIR, "distance.txt")
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")
NUMBER_RE = re.compile(r"-?\d+(?:[.,]\d+)?")

CAM_SETTINGS = {
    "framesize": FRAME_SIZE,
    "quality": JPEG_QUALITY,
    "brightness": 1,
    "contrast": 1,
    "ae_level": 1,
    "led_intensity": LED_INTENSITY,
}

_client = None


# ---------------- camera ----------------
def cam_set(var, val):
    r = requests.get(f"http://{CAM_IP}/control",
                     params={"var": var, "val": val}, timeout=5)
    if r.status_code != 200:
        print(f"(reglage camera '{var}' refuse : HTTP {r.status_code})")


def capture(save_as=None):
    """Photo ESP32-CAM (BGR). save_as : chemin pour sauvegarder le JPEG."""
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
    if save_as:
        cv2.imwrite(save_as, img)
    return img


# ---------------- distance ----------------
def get_distance():
    """Distance (cm) ecrite par button_launcher.py, ou -1.0 si indisponible."""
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


# ---------------- Gemini ----------------
def image_part(img, quality=92):
    from google.genai import types
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return types.Part.from_bytes(data=buf.tobytes(), mime_type="image/jpeg")


def ask_gemini(parts, prompt, json_mode=False, temperature=None):
    """parts : liste de Part (image, audio...). Retourne le texte brut."""
    global _client
    from google import genai
    from google.genai import types

    if _client is None:
        _client = genai.Client(api_key=GEMINI_API_KEY)
    cfg = types.GenerateContentConfig(
        response_mime_type="application/json" if json_mode else None,
        temperature=temperature,
    )
    resp = _client.models.generate_content(
        model=GEMINI_MODEL, contents=list(parts) + [prompt], config=cfg)
    return (resp.text or "").strip()


def parse_json(text):
    """Extrait un dict d'une reponse Gemini (tolere ```json et listes)."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    data = json.loads(text)
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        raise ValueError("JSON inattendu")
    return data


# ---------------- journal des detections ----------------
def load_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def log_event(kind, text, image_path=None):
    """Ajoute un evenement (scene, question, billet, medicament, visage...)."""
    try:
        history = load_history()
        history.append({"t": time.time(), "kind": kind,
                        "text": text, "image": image_path})
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(history[-HISTORY_SIZE:], f, ensure_ascii=False, indent=1)
        os.replace(tmp, HISTORY_FILE)
    except Exception as e:
        print("(journal non ecrit :", e, ")")


def ago(seconds):
    s = int(seconds)
    if s < 60:
        return f"il y a {s} seconde{'s' if s > 1 else ''}"
    m = s // 60
    if m < 60:
        return f"il y a {m} minute{'s' if m > 1 else ''}"
    h = m // 60
    return f"il y a {h} heure{'s' if h > 1 else ''}"


# ---------------- voix ----------------
_gtts_retry_at = 0.0
_online_cache = (0.0, True)

_VOICE_HINTS = {
    "fr": ("french", "fran", "fr-", "fr_", "hortense", "julie", "paul", "denise"),
    "ar": ("arabic", "arab", "ar-", "ar_", "hoda", "naayf", "hamed", "zariyah"),
    "en": ("english", "en-", "en_", "zira", "david", "hazel"),
}


def internet_ok():
    """Test rapide (resultat garde 20 s) pour eviter d'attendre gTTS pour rien."""
    global _online_cache
    ts, val = _online_cache
    if time.time() - ts < 20:
        return val
    try:
        socket.create_connection(("8.8.8.8", 53), timeout=1.5).close()
        val = True
    except OSError:
        val = False
    _online_cache = (time.time(), val)
    return val


def clean_for_speech(text):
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


def _play(path):
    import pygame
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    pygame.mixer.music.load(path)
    pygame.mixer.music.play()
    while pygame.mixer.music.get_busy():
        time.sleep(0.1)
    pygame.mixer.music.unload()


def _speak_gtts(text, lang):
    from gtts import gTTS
    path = os.path.join(tempfile.gettempdir(), "vision_voice.mp3")
    gTTS(text=text, lang=lang).save(path)
    _play(path)


def _speak_piper(text, lang):
    model = PIPER_MODELS.get(lang)
    if not model or not os.path.exists(model):
        raise RuntimeError("pas de modele Piper pour " + lang)
    path = os.path.join(tempfile.gettempdir(), "vision_piper.wav")
    subprocess.run([PIPER_EXE, "--model", model, "--output_file", path],
                   input=text.encode("utf-8"), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=30)
    _play(path)


def _speak_pyttsx3(text, lang):
    import importlib
    pyttsx3 = importlib.import_module("pyttsx3")
    engine = pyttsx3.init()  # un moteur par appel : evite un blocage connu
    hints = _VOICE_HINTS.get(lang, ())
    for v in engine.getProperty("voices"):
        blob = f"{v.id} {v.name} {' '.join(str(x) for x in (v.languages or []))}".lower()
        if any(h in blob for h in hints):
            engine.setProperty("voice", v.id)
            break
    else:
        print(f"(aucune voix hors-ligne '{lang}' : voix par defaut)")
    engine.setProperty("rate", 170)
    engine.say(text)
    engine.runAndWait()
    engine.stop()


def speak(text, lang=None, urgent=False):
    """
    Dit le texte. Ordre : gTTS (si Internet) -> Piper -> pyttsx3.
    urgent=True (alerte obstacle...) : voix locale d'abord, sans latence reseau.
    """
    global _gtts_retry_at
    lang = lang or TTS_LANG
    if not text.strip():
        return
    engines = []
    if not urgent and time.time() >= _gtts_retry_at and internet_ok():
        engines.append(("gTTS", _speak_gtts))
    if lang in PIPER_MODELS:
        engines.append(("Piper", _speak_piper))
    engines.append(("pyttsx3", _speak_pyttsx3))
    if urgent:  # voix locale d'abord, gTTS en dernier recours
        engines.sort(key=lambda e: e[0] == "gTTS")

    for name, fn in engines:
        try:
            fn(text, lang)
            return
        except Exception as e:
            print(f"(voix {name} indisponible : {e})")
            if name == "gTTS":
                _gtts_retry_at = time.time() + 60  # reessaie dans 1 minute
    print("(aucune voix disponible)")


def split_sentences(text):
    parts = re.split(r"(?<=[.!?؟])\s+|\n+", text)
    return [p for p in (clean_for_speech(p) for p in parts) if len(p) >= 2]


def speak_auto(text, urgent=False):
    """Lit le texte phrase par phrase, chaque groupe dans sa langue."""
    groups = []
    for sentence in split_sentences(text):
        lang = detect_lang(sentence)
        if groups and groups[-1][0] == lang and len(groups[-1][1]) < 3:
            groups[-1][1].append(sentence)
        else:
            groups.append([lang, [sentence]])
    for lang, sentences in groups:
        speak(". ".join(sentences), lang, urgent=urgent)