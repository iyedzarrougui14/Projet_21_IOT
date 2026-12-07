"""
ESP32-CAM OCR reader : capture -> pretraitement -> OCR (francais) -> voix.
Appuie sur Entree pour capturer, 'q' puis Entree pour quitter.

Installation (une seule fois) :
  1) Installer Tesseract (Windows : build UB Mannheim) + cocher la langue French
  2) pip install requests opencv-python pytesseract gTTS pygame numpy
"""
import os
import re
import time
import tempfile

import cv2
import numpy as np
import pygame
import pytesseract
import requests
from gtts import gTTS

# ---------- A MODIFIER ----------
CAM_IP = "192.168.113.222"
OCR_LANG = "fra"          # "fra", "fra+eng", "fra+ara" (apres install des langues)
TTS_LANG = "fr"
USE_GEMINI = True                      # False = Tesseract seulement
GEMINI_MODEL = "gemini-3.5-flash-lite"
# La cle API se met dans la variable d'environnement GEMINI_API_KEY
# (PowerShell : $env:GEMINI_API_KEY="ta_cle")  ou colle-la ici :
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
TESSERACT_PATH = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
# --------------------------------

if os.path.exists(TESSERACT_PATH):
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_PATH


def gemini_ocr(img):
    from google import genai
    from google.genai import types

    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = ("Transcris fidelement tout le texte lisible de cette photo "
              "(texte possiblement incline). Reponds uniquement avec le texte, "
              "sans commentaire. S'il n'y a aucun texte lisible, reponds : VIDE.")
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[types.Part.from_bytes(data=buf.tobytes(),
                                        mime_type="image/jpeg"), prompt],
    )
    text = (resp.text or "").strip()
    return "" if text.upper() == "VIDE" else text


def capture():
    # on jette une premiere image (l'exposition se stabilise), puis on prend la bonne
    # resolution haute (UXGA 1600x1200) + bonne qualite JPEG pour l'OCR
    requests.get(f"http://{CAM_IP}/control?var=framesize&val=13", timeout=10)
    requests.get(f"http://{CAM_IP}/control?var=quality&val=10", timeout=10)
    time.sleep(0.8)
    for _ in range(2):  # images jetees : l'exposition se stabilise
        requests.get(f"http://{CAM_IP}/capture", timeout=10)
        time.sleep(0.3)
    r = requests.get(f"http://{CAM_IP}/capture", timeout=10)
    r.raise_for_status()
    img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    return img


def deskew(gray):
    inv = cv2.bitwise_not(gray)
    thr = cv2.threshold(inv, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
    coords = np.column_stack(np.where(thr > 0))
    if len(coords) < 100:
        return gray
    angle = cv2.minAreaRect(coords)[-1]
    angle = -(90 + angle) if angle < -45 else -angle
    if abs(angle) > 20:
        return gray
    h, w = gray.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_REPLICATE)


def preprocess(img):
    # canal vert = meilleur contraste quand le papier a une teinte verte
    gray = img[:, :, 1]
    if gray.shape[1] < 1200:  # inutile d'agrandir une image deja grande
        gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    # on garde une image en niveaux de gris : Tesseract binarise mieux tout seul
    return gray


def rotate(gray, angle):
    h, w = gray.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_REPLICATE)


def ocr_best_angle(gray):
    """Essaie plusieurs rotations et garde celle avec la meilleure confiance."""
    best_score, best_text, best_img = -1, "", gray
    for angle in (0, -10, 10, -20, 20, -30, 30, -40, 40):
        g = rotate(gray, angle) if angle else gray
        data = pytesseract.image_to_data(g, lang=OCR_LANG, config="--psm 6",
                                         output_type=pytesseract.Output.DICT)
        confs = [float(c) for c, t in zip(data["conf"], data["text"])
                 if float(c) > 0 and len(t.strip()) > 1]
        score = (sum(confs) / len(confs)) * min(len(confs), 30) if confs else 0
        if score > best_score:
            best_score, best_img = score, g
            best_text = pytesseract.image_to_string(g, lang=OCR_LANG,
                                                    config="--psm 6")
            best_angle = angle
    print(f"(rotation retenue : {best_angle} degres)")
    return best_text, best_img


def clean(text):
    # garde les lignes surtout latines/chiffres (evite de lire du charabia arabe)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if len(line) < 3:
            continue
        good = len(re.findall(r"[A-Za-z0-9\u00C0-\u00FF]", line))
        if good / len(line) >= 0.6:
            lines.append(line)
    return ". ".join(lines)


def clean_for_speech(text):
    """Nettoie le texte uniquement pour la voix (l'affichage reste intact)."""
    lines = []
    for line in text.splitlines():
        # enleve etoiles, #, puces, tirets decoratifs, etc.
        line = re.sub(r"[^\w\s,.;:!?'’%/-]", " ", line, flags=re.UNICODE)
        line = line.replace("_", " ")
        line = re.sub(r"(?<!\w)[-/]+(?!\w)", " ", line)   # tirets isoles
        line = re.sub(r"\s+", " ", line).strip(" -")
        if line:
            lines.append(line.rstrip(".,;:") )
    return ". ".join(lines)


def speak(text):
    path = os.path.join(tempfile.gettempdir(), "ocr_voice.mp3")
    gTTS(text=text, lang=TTS_LANG).save(path)
    pygame.mixer.init()
    pygame.mixer.music.load(path)
    pygame.mixer.music.play()
    while pygame.mixer.music.get_busy():
        time.sleep(0.1)
    pygame.mixer.quit()


def main():
    print("Entree = capturer et lire | q + Entree = quitter")
    while True:
        if input("> ").strip().lower() == "q":
            break
        try:
            img = capture()
        except Exception as e:
            print("Erreur camera :", e)
            continue
        cv2.imwrite("capture.jpg", img)
        text = ""
        if USE_GEMINI and GEMINI_API_KEY:
            try:
                text = gemini_ocr(img)
                print("(OCR : Gemini)")
            except Exception as e:
                print("Gemini indisponible, bascule sur Tesseract :", e)
        if not text:
            proc = preprocess(img)
            raw, best = ocr_best_angle(proc)
            cv2.imwrite("capture_prepared.png", best)
            text = clean(raw)
            print("(OCR : Tesseract)")
        print("\n--- Texte detecte ---")
        print(text or "(rien de lisible)")
        print("---------------------\n")
        if text:
            try:
                spoken = clean_for_speech(text)
                if spoken:
                    speak(spoken)
            except Exception as e:
                print("Erreur voix (internet requis pour gTTS) :", e)


if __name__ == "__main__":
    main()