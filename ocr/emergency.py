"""
Bouton SOS (appui long 3 s) + journal vocal des dernieres detections.

SOS : envoie par Telegram la derniere photo (scene.jpg), une description de
cette photo (Gemini) et la position a un proche de confiance.
Journal : h + ENTREE rejoue les 3 dernieres detections ("il y a 30 secondes ...").

Configuration Telegram (PowerShell, une seule fois) :
  setx TELEGRAM_BOT_TOKEN "le_token"      (ne jamais l'ecrire dans le code)
  setx TELEGRAM_CHAT_ID  "8982647440"     (ou renseigne DEFAULT_CHAT_ID)
  puis rouvre PowerShell.
Si TELEGRAM_CHAT_ID et DEFAULT_CHAT_ID sont vides, le script prend le dernier
chat qui a ecrit au bot (commande c). Prefere fixer l'ID : sinon un inconnu
qui ecrit au bot pourrait recevoir tes alertes.

Bouton :
  A) button_launcher.py ecrit l'etat du bouton dans button_state.txt
     (1 = appuye, 0 = relache) a chaque changement :
         with open("button_state.txt", "w") as f:
             f.write("1" if pressed else "0")
     ce script detecte alors l'appui long de 3 s.
  B) button_launcher.py detecte lui-meme l'appui long et appelle :
         from emergency_logger import send_sos
         send_sos()

Position : gps.txt ("lat,lon", ex. "35.8256,10.6084", ecrit par une appli GPS
ou un module) si recent, sinon position par adresse IP. L'IP d'un reseau
mobile donne souvent l'emplacement de l'operateur : elle peut etre FAUSSE.

  s + ENTREE : declencher le SOS a la main (test)
  c + ENTREE : afficher / verifier le chat_id Telegram
  h + ENTREE : rejouer les 3 dernieres detections
  q + ENTREE : quitter
"""
import os
import subprocess
import sys
import threading
import time

import requests

from vision_common import (BASE_DIR, DISTANCE_FILE, GEMINI_API_KEY, NUMBER_RE,
                           ago, ask_gemini, capture, image_part, internet_ok,
                           load_history, log_event, speak, speak_auto)

DEFAULT_BOT_TOKEN = "9004144169:AAG0ktFygdzaj1ljAhQYKEWR9BCB9oNsirs"            # laisse vide : utilise $env:TELEGRAM_BOT_TOKEN
DEFAULT_CHAT_ID = "8982647440"    # ton chat Telegram (vide = detection auto)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", DEFAULT_BOT_TOKEN).strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID).strip()

LONG_PRESS_S = 3.0
SOS_COOLDOWN_S = 30             # evite les alertes en rafale
SCENE_MAX_AGE_S = 120           # photo plus vieille = on en reprend une
GPS_MAX_AGE_S = 120
SEND_RETRIES = 3

# Lecture directe de l'Arduino (EVENT:SOS / EVENT:FALL / EVENT:CANCEL / BTN:...)
# Carte du bouton (MPU-6050 + bouton) sur COM3. Un seul programme peut ouvrir
# un port : ferme le moniteur serie de l'Arduino IDE, sinon cette lecture est
# simplement desactivee. COM4 (capteur) reste a button_launcher.py.
USE_SERIAL = True
SERIAL_PORT = "COM3"
# True seulement si CETTE carte est celle qui fournit la distance (sinon elle
# ecraserait le distance.txt ecrit par button_launcher.py a partir de COM4).
WRITE_DISTANCE = False
BAUD = 9600
GRACE_S = 3.5                   # delai pour annuler (bouton) avant l'envoi

BUTTON_FILE = os.path.join(BASE_DIR, "button_state.txt")
GPS_FILE = os.path.join(BASE_DIR, "gps.txt")
SCENE_FILE = os.path.join(BASE_DIR, "scene.jpg")

_last_sos = 0.0
_sos_lock = threading.Lock()
_chat_id_lock = threading.Lock()


# ---------------- position ----------------
def get_position():
    """(lat, lon, source) ou None."""
    try:
        if os.path.exists(GPS_FILE) and time.time() - os.path.getmtime(GPS_FILE) < GPS_MAX_AGE_S:
            with open(GPS_FILE, "r", encoding="utf-8") as f:
                lat, lon = [float(x) for x in f.read().replace(";", ",").split(",")[:2]]
            return lat, lon, "GPS"
    except Exception:
        pass
    try:
        r = requests.get(
            "http://ip-api.com/json/?fields=status,lat,lon,city",
            timeout=5,
        ).json()
        if r.get("status") == "success":
            return (r["lat"], r["lon"],
                    f"très approximative, par IP, peut être fausse ({r.get('city', '?')})")
    except Exception:
        pass
    return None


# ---------------- Telegram ----------------
def _tg_get(method, **kwargs):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    r = requests.get(url, timeout=15, **kwargs)
    r.raise_for_status()
    return r.json()


def _tg_post(method, **kwargs):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    r = requests.post(url, timeout=20, **kwargs)
    r.raise_for_status()
    return r.json()


def resolve_chat_id(force_refresh=False):
    """Retourne le chat_id configure ou le recupere via getUpdates."""
    global TELEGRAM_CHAT_ID
    with _chat_id_lock:
        if TELEGRAM_CHAT_ID and not force_refresh:
            return TELEGRAM_CHAT_ID
        if not TELEGRAM_TOKEN:
            return ""
        try:
            payload = _tg_get("getUpdates", params={"limit": 20})
            for item in reversed(payload.get("result", [])):
                for key in ("message", "edited_message", "channel_post", "callback_query"):
                    obj = item.get(key)
                    if not isinstance(obj, dict):
                        continue
                    chat = obj.get("chat") or (obj.get("message") or {}).get("chat")
                    if isinstance(chat, dict) and chat.get("id") is not None:
                        TELEGRAM_CHAT_ID = str(chat["id"]).strip()
                        return TELEGRAM_CHAT_ID
        except Exception as e:
            print("(Recuperation chat_id Telegram impossible :", e, ")")
        return TELEGRAM_CHAT_ID


def telegram_send(text, photo_path=None, position=None, chat_id=None):
    target = (chat_id or resolve_chat_id()).strip()
    if not TELEGRAM_TOKEN or not target:
        raise RuntimeError(
            "Token ou chat_id manquant. Definis TELEGRAM_BOT_TOKEN / "
            "TELEGRAM_CHAT_ID, ou envoie un message au bot puis tape 'c'.")

    base = {"chat_id": target}
    if photo_path and os.path.exists(photo_path):
        with open(photo_path, "rb") as f:
            _tg_post("sendPhoto", data={**base, "caption": text[:1000]},
                     files={"photo": f})
    else:
        _tg_post("sendMessage", data={**base, "text": text})

    if position:
        _tg_post("sendLocation", data={**base, "latitude": position[0],
                                       "longitude": position[1]})


# ---------------- SOS ----------------
def last_scene_text():
    """Secours : derniere detection fiable du journal (scene, question, visage)."""
    for ev in reversed(load_history()):
        if ev.get("kind") in ("scene", "question", "visage"):
            return f"{ev['text']} ({ago(time.time() - ev['t'])})"
    return None


def fresh_photo():
    """scene.jpg si recent, sinon nouvelle photo, sinon l'ancienne."""
    try:
        if os.path.exists(SCENE_FILE) and time.time() - os.path.getmtime(SCENE_FILE) < SCENE_MAX_AGE_S:
            return SCENE_FILE
        capture(save_as=SCENE_FILE)
    except Exception as e:
        print("(photo SOS :", e, ")")
    return SCENE_FILE if os.path.exists(SCENE_FILE) else None


def describe_photo(photo):
    """Description de LA photo envoyee (coherente avec l'image), ou None."""
    if not (photo and GEMINI_API_KEY and internet_ok()):
        return None
    try:
        import cv2
        return ask_gemini(
            [image_part(cv2.imread(photo))],
            "Decris en deux phrases courtes ce que montre cette photo "
            "(lieu, personnes, danger eventuel), sans rien inventer.",
            temperature=0,
        )
    except Exception as e:
        print("(description SOS :", e, ")")
        return None


def send_sos():
    """Envoie l'alerte. Utilisable depuis button_launcher.py. True si envoyee."""
    global _last_sos
    with _sos_lock:
        if time.time() - _last_sos < SOS_COOLDOWN_S:
            print("(SOS deja envoye il y a peu)")
            return False
        _last_sos = time.time()

    speak("Alerte S O S en cours d'envoi.", "fr", urgent=True)
    chat_id = resolve_chat_id()
    if not (TELEGRAM_TOKEN and chat_id):
        speak("Telegram n'est pas configuré.", "fr", urgent=True)
        print("TELEGRAM_BOT_TOKEN ou chat_id manquant (voir l'en-tete du script).")
        return False

    photo = fresh_photo()
    description = describe_photo(photo) or last_scene_text()
    pos = get_position()

    lines = [
        "🚨 SOS : j'ai besoin d'aide.",
        f"Heure : {time.strftime('%d/%m/%Y %H:%M:%S')}",
        f"Scène : {description or 'description indisponible'}",
    ]
    if photo:
        age = time.time() - os.path.getmtime(photo)
        if age > SCENE_MAX_AGE_S:
            lines.append(f"⚠️ Photo ancienne ({ago(age)}) : caméra injoignable.")
    else:
        lines.append("⚠️ Aucune photo disponible.")
    if pos:
        lines.append(f"Position ({pos[2]}) : https://maps.google.com/?q={pos[0]},{pos[1]}")
    else:
        lines.append("Position : indisponible")
    message = "\n".join(lines)

    for attempt in range(1, SEND_RETRIES + 1):
        try:
            telegram_send(message, photo, pos, chat_id=chat_id)
            log_event("sos", "Alerte SOS envoyée")
            speak("Alerte envoyée.", "fr", urgent=True)
            return True
        except Exception as e:
            print(f"Envoi SOS echoue ({attempt}/{SEND_RETRIES}) : {e}")
            time.sleep(2)

    speak("Échec de l'envoi de l'alerte. Vérifie la connexion.", "fr", urgent=True)
    return False


# ---------------- bouton (appui long) ----------------
def read_button():
    try:
        with open(BUTTON_FILE, "r", encoding="utf-8") as f:
            return f.read().strip() == "1"
    except Exception:
        return False


def watch_button():
    pressed_since, fired = None, False
    while True:
        now = time.time()
        if read_button():
            if pressed_since is None:
                pressed_since, fired = now, False
            elif not fired and now - pressed_since >= LONG_PRESS_S:
                fired = True
                threading.Thread(target=send_sos, daemon=True).start()
        else:
            pressed_since, fired = None, False
        time.sleep(0.05)


# ---------------- journal vocal ----------------
def replay_history(n=3):
    events = [e for e in load_history() if e.get("kind") != "sos"][-n:]
    if not events:
        speak("Je n'ai rien en mémoire.", "fr")
        return
    now = time.time()
    for ev in reversed(events):  # du plus recent au plus ancien
        text = ev["text"].replace("\n", " ")
        if len(text) > 220:
            text = text[:220].rsplit(" ", 1)[0]
        line = f"{ago(now - ev['t']).capitalize()} : {text}"
        print(line)
        speak_auto(line)


# ---------------- Arduino (port serie) ----------------
_cancel_event = threading.Event()

# Clics du bouton -> scripts (adapte les noms a tes fichiers)
SCRIPT_SINGLE = "detection_objet.py"   # 1 clic  : detection d'objet
SCRIPT_DOUBLE = "scene_describer.py"   # 2 clics : description de la scene
SCRIPT_TRIPLE = "ocr_reader.py"        # 3 clics : lecture de texte
SCRIPT_TIMEOUT_S = 90

_script_lock = threading.Lock()


def run_script(name):
    """Lance UNE analyse du script (il recoit ENTREE puis la fin de l'entree)."""
    path = os.path.join(BASE_DIR, name)
    if not os.path.exists(path):
        print(f"({name} introuvable dans {BASE_DIR})")
        speak("Script introuvable.", "fr", urgent=True)
        return
    if not _script_lock.acquire(blocking=False):
        print("(une analyse est deja en cours : clic ignore)")
        return
    try:
        print(f"[Bouton] lancement de {name}")
        subprocess.run([sys.executable, path], input="\n", text=True,
                       cwd=BASE_DIR, timeout=SCRIPT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print(f"({name} arrete : plus de {SCRIPT_TIMEOUT_S} s)")
    except Exception as e:
        print(f"({name} : {e})")
    finally:
        _script_lock.release()


BUTTON_ACTIONS = {
    "BTN:SINGLE": lambda: run_script(SCRIPT_SINGLE),
    "BTN:DOUBLE": lambda: run_script(SCRIPT_DOUBLE),
    "BTN:TRIPLE": lambda: run_script(SCRIPT_TRIPLE),
}

# Le croquis Arduino ne connait que SINGLE et DOUBLE. 3 clics rapides donnent :
#   BTN:DOUBLE (apres le 2e clic), puis BTN:SINGLE (le 3e clic, ~0,5 s apres).
# On reconnait donc un triple clic = DOUBLE suivi d'un SINGLE dans ce delai.
# Consequence : le double clic est execute avec ce delai de retard.
TRIPLE_WINDOW_S = 1.2
_double_timer = None
_click_lock = threading.Lock()


def _fire(name):
    action = BUTTON_ACTIONS.get(name)
    if action:
        threading.Thread(target=action, daemon=True).start()


def _double_expired():
    global _double_timer
    with _click_lock:
        if _double_timer is None:   # deja traite (triple clic ou 4 clics)
            return
        _double_timer = None
    _fire("BTN:DOUBLE")


def handle_button(line):
    global _double_timer
    with _click_lock:
        if line == "BTN:DOUBLE":
            if _double_timer is not None:   # 4 clics : on ignore le tout
                _double_timer.cancel()
                _double_timer = None
                print("(4 clics : ignores)")
                return
            _double_timer = threading.Timer(TRIPLE_WINDOW_S, _double_expired)
            _double_timer.daemon = True
            _double_timer.start()
        elif line == "BTN:SINGLE":
            if _double_timer is not None:   # DOUBLE puis SINGLE = triple clic
                _double_timer.cancel()
                _double_timer = None
                print("[Bouton] triple clic")
                _fire("BTN:TRIPLE")
            else:
                _fire("BTN:SINGLE")


_alert_pending = False
_alert_lock = threading.Lock()


def handle_alert(kind):
    """kind = SOS ou FALL. Attend GRACE_S un EVENT:CANCEL, sinon envoie."""
    global _alert_pending
    with _alert_lock:
        if _alert_pending:  # evenements repetes pendant le delai : ignores
            return
        _alert_pending = True
    try:
        _cancel_event.clear()
        print(f"[Arduino] EVENT:{kind} : envoi dans {GRACE_S:.1f} s sauf annulation")
        if _cancel_event.wait(GRACE_S):
            print("[Arduino] alerte annulee, rien n'est envoye")
            return
        send_sos()
    finally:
        _alert_pending = False


def write_distance(value):
    if not WRITE_DISTANCE:
        return
    try:
        with open(DISTANCE_FILE, "w", encoding="utf-8") as f:
            f.write(str(value))
    except OSError:
        pass


def serial_listener():
    try:
        import serial
        ser = serial.Serial(SERIAL_PORT, BAUD, timeout=1)
    except Exception as e:
        print(f"(Arduino {SERIAL_PORT} indisponible : {e})\n"
              "(lecture du bouton Arduino desactivee : ferme button_launcher.py "
              "ou le moniteur serie, ou installe pyserial)")
        return
    time.sleep(2)  # l'Arduino redemarre a l'ouverture du port
    print(f"Arduino connecte sur {SERIAL_PORT}.")
    last_value, last_write = None, 0.0
    while True:
        try:
            line = ser.readline().decode(errors="ignore").strip()
        except Exception as e:
            print("(port serie perdu :", e, ")")
            return
        if line.startswith("EVENT:"):
            kind = line[6:]
            if kind in ("SOS", "FALL"):
                threading.Thread(target=handle_alert, args=(kind,), daemon=True).start()
            elif kind == "CANCEL":
                _cancel_event.set()
        elif line.startswith("BTN:"):
            handle_button(line)
        elif line.startswith("Distance:"):
            m = NUMBER_RE.search(line)
            last_value = -1 if ("Hors" in line or not m) else m.group().replace(",", ".")
            write_distance(last_value)
            last_write = time.time()
        # l'Arduino n'ecrit que si la distance change : on rafraichit le fichier
        if last_value is not None and time.time() - last_write > 2:
            write_distance(last_value)
            last_write = time.time()


def main():
    if USE_SERIAL:
        threading.Thread(target=serial_listener, daemon=True).start()
    if not TELEGRAM_TOKEN:
        print('TELEGRAM_BOT_TOKEN non defini : $env:TELEGRAM_BOT_TOKEN="le_token"')
    threading.Thread(target=watch_button, daemon=True).start()
    cid = resolve_chat_id()
    if cid:
        print(f"Telegram chat_id : {cid}")
    else:
        print("chat_id non detecte : envoie un message au bot, puis tape 'c'.")

    print(f"Appui long {LONG_PRESS_S:.0f} s sur le bouton = SOS "
          "(via button_state.txt, voir l'en-tete du script)")
    print("s = SOS (test) | c = verifier chat_id | "
          "h = rejouer les 3 dernieres detections | q = quitter")
    while True:
        cmd = input("\n> ").strip().lower()
        if cmd == "q":
            break
        if cmd == "c":
            cid = resolve_chat_id(force_refresh=True)
            print(f"chat_id actuel : {cid or '(non trouve)'}")
        elif cmd == "h":
            replay_history()
        elif cmd == "s":
            send_sos()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nArret.")