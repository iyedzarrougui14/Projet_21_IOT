"""
Question vocale interactive : tu poses une question a l'oral, la camera
prend une photo, Gemini repond en une phrase courte.

  ENTREE      : poser une question a voix haute (ENTREE pour finir de parler)
  t + ENTREE  : taper la question au clavier (si pas de micro)
  r + ENTREE  : repeter la derniere reponse
  q + ENTREE  : quitter

La question audio est envoyee a Gemini avec la photo : un seul appel, pas
besoin de SpeechRecognition ni de PyAudio (souvent penibles sous Windows).

Installation :
  pip install sounddevice  (+ les paquets de vision_common.py)
"""
import io
import wave

import numpy as np

from vision_common import (GEMINI_API_KEY, ask_gemini, capture, get_distance,
                           image_part, log_event, parse_json, speak)

SAMPLE_RATE = 16000
MAX_RECORD_S = 20

PROMPT = (
    "Tu es les yeux d'une personne qui ne voit pas. {source} "
    "Reponds en UNE phrase courte, dans la langue de la question. "
    "Base-toi uniquement sur ce qui est visible sur la photo. Si tu ne peux "
    "pas repondre avec certitude (flou, hors champ, texte illisible, objet "
    "absent), dis-le et suggere de rapprocher ou de tourner la camera. "
    "N'invente jamais une date, un nombre ou un nom. Pas de symboles, pas de "
    "markdown, pas d'emoji.{dist}\n"
    'Reponds en JSON : {{"question": "<la question comprise>", '
    '"reponse": "<ta phrase>", "langue": "fr" ou "en" ou "ar"}}'
)


def record_question():
    """Enregistre au micro jusqu'a ENTREE. Retourne des octets WAV ou None."""
    import sounddevice as sd

    chunks = []

    def callback(indata, frames, t, status):
        chunks.append(indata.copy())

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                        callback=callback):
        input("  Parle... puis ENTREE pour terminer ")
    if not chunks:
        return None
    audio = np.concatenate(chunks)[: SAMPLE_RATE * MAX_RECORD_S]
    if len(audio) < SAMPLE_RATE * 0.5:
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(audio.tobytes())
    return buf.getvalue()


def answer(img, audio=None, question=None):
    from google.genai import types

    d = get_distance()
    dist = (f" Le capteur mesure un obstacle a environ {round(d)} centimetres "
            "devant la camera (utilise cette valeur si on te demande une distance)."
            if d > 0 else "")
    parts = [image_part(img)]
    if audio:
        parts.append(types.Part.from_bytes(data=audio, mime_type="audio/wav"))
        source = "La question de l'utilisateur est dans l'enregistrement audio."
    else:
        source = f"Question de l'utilisateur : {question}"
    raw = ask_gemini(parts, PROMPT.format(source=source, dist=dist),
                     json_mode=True, temperature=0.2)
    try:
        data = parse_json(raw)
        reply = str(data.get("reponse", "")).strip()
        lang = data.get("langue", "fr")
        asked = str(data.get("question", "")).strip()
    except Exception:
        reply, lang, asked = raw, "fr", ""
    return asked, reply, lang if lang in ("fr", "en", "ar") else "fr"


def main():
    if not GEMINI_API_KEY:
        print('Definis d\'abord la cle : $env:GEMINI_API_KEY="ta_cle"')
        return
    print("ENTREE = question vocale | t = taper | r = repeter | q = quitter")
    last_reply, last_lang = "", "fr"

    while True:
        cmd = input("\n> ").strip().lower()
        if cmd == "q":
            break
        if cmd == "r":
            if last_reply:
                speak(last_reply, last_lang)
            else:
                print("(rien a repeter)")
            continue

        audio, question = None, None
        if cmd == "t":
            question = input("Question : ").strip()
            if not question:
                continue
        else:
            try:
                speak("Je t'écoute.", "fr")
                audio = record_question()
            except Exception as e:
                print("Micro indisponible :", e)
                question = input("Tape ta question : ").strip()
                if not question:
                    continue
            if audio is None and question is None:
                print("(rien enregistre)")
                continue

        try:
            img = capture(save_as="scene.jpg")  # photo prise APRES la question
            asked, reply, lang = answer(img, audio, question)
        except Exception as e:
            print("Erreur :", e)
            speak("Je n'ai pas pu analyser l'image.", "fr", urgent=True)
            continue

        if not reply:
            reply = "Je n'ai pas compris la question."
        print(f"Q : {asked or question or '(audio)'}\nR : {reply}")
        log_event("question", f"{asked or question or 'question'} : {reply}",
                  "scene.jpg")
        last_reply, last_lang = reply, lang
        speak(reply, lang)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nArret.")
