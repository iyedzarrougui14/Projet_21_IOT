"""
Lecteur de billets de banque et de medicaments (prompts stricts, zero invention).

  b + ENTREE : billets    (devise, valeur, nombre de billets, total)
  m + ENTREE : medicament (nom, dosage, posologie, date d'expiration)
  r + ENTREE : repeter
  q + ENTREE : quitter

Principe anti-hallucination :
  - temperature 0, sortie JSON, champ null si illisible
  - la phrase annoncee est construite par le CODE a partir des champs,
    pas ecrite librement par le modele
  - un billet ou une info incertaine est annonce comme tel
Pour le medicament, la date d'expiration est comparee a la date du jour.
"""
import datetime
import re
from collections import Counter

from vision_common import (GEMINI_API_KEY, ask_gemini, capture, image_part,
                           log_event, parse_json, speak)

PROMPT_BILLETS = (
    "Tu analyses la photo d'un ou plusieurs billets de banque pour une "
    "personne non voyante. Regles strictes :\n"
    "- N'identifie que ce qui est clairement lisible (chiffre de la valeur, "
    "nom de la devise ou du pays). Ne deduis rien de la couleur seule.\n"
    "- Billet partiellement visible, plie, flou ou ambigu : certitude "
    '"faible" et valeur null.\n'
    "- Compte chaque billet distinct une seule fois. N'invente aucun billet.\n"
    'JSON exact : {"billets": [{"devise": "dinar tunisien" ou "euro" ou '
    '"dollar americain" ou autre nom de devise, ou "inconnue", '
    '"valeur": nombre ou null, "certitude": "haute" ou "moyenne" ou '
    '"faible"}], "remarque": ""}\n'
    'Aucun billet visible : {"billets": [], "remarque": "aucun billet visible"}'
)

PROMPT_MEDS = (
    "Tu lis la boite ou la plaquette d'un medicament pour une personne non "
    "voyante. Regles strictes :\n"
    "- Copie exactement ce qui est ecrit. Si une information n'est pas "
    "clairement lisible, mets null. N'invente et ne complete JAMAIS (pas de "
    "posologie 'habituelle', pas de date devinee).\n"
    "- Ignore le texte marketing, les slogans et les logos.\n"
    '- "nom" : nom commercial du produit. "dosage" : ex "500 mg", "1 g / 5 ml".\n'
    '- "posologie" : seulement si une instruction de prise est ecrite.\n'
    '- "expiration" : uniquement la date precedee de EXP, Exp, Expire, '
    "Peremption, Utiliser avant ou equivalent arabe. Ne prends pas la date de "
    "fabrication (FAB, MFG, Mfd). Garde le format ecrit (ex 08/2027).\n"
    'JSON exact : {"nom": null, "dosage": null, "forme": null, '
    '"posologie": null, "expiration": null, "remarque": ""}\n'
    "Si ce n'est pas un medicament ou rien n'est lisible, mets tout a null et "
    'explique dans "remarque" (ex : "photo floue, rapproche la boite").'
)

MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]


# ---------------- billets ----------------
def plural(devise, n):
    if n <= 1:
        return devise
    return " ".join(w if w.endswith("s") else w + "s" for w in devise.split())


def fmt_num(v):
    v = float(v)
    return str(int(v)) if v.is_integer() else str(v).replace(".", ",")


def sentence_billets(data):
    billets = data.get("billets") or []
    if not billets:
        return "Je ne vois aucun billet. Pose-le à plat devant la caméra."

    sure, unsure = Counter(), 0
    for b in billets:
        valeur, devise = b.get("valeur"), str(b.get("devise") or "inconnue")
        try:
            valeur = float(valeur) if valeur is not None else None
        except (TypeError, ValueError):
            valeur = None
        if b.get("certitude") == "faible" or valeur is None or devise == "inconnue":
            unsure += 1
        else:
            sure[(devise, valeur)] += 1

    parts = []
    for (devise, valeur), n in sure.items():
        unit = plural(devise, valeur)
        parts.append(f"{n} billet{'s' if n > 1 else ''} de {fmt_num(valeur)} {unit}")
    if unsure:
        parts.append(f"{unsure} billet{'s' if unsure > 1 else ''} "
                     "que je n'arrive pas à identifier avec certitude")

    total_count = sum(sure.values()) + unsure
    text = f"Je vois {total_count} billet{'s' if total_count > 1 else ''} : " + ", ".join(parts) + "."

    devises = {d for d, _ in sure}
    if sure and not unsure and len(devises) == 1:
        total = sum(v * n for (_, v), n in sure.items())
        devise = next(iter(devises))
        text += f" Total : {fmt_num(total)} {plural(devise, total)}."
    if unsure or any(b.get("certitude") == "moyenne" for b in billets):
        text += " Je ne suis pas sûr à cent pour cent : fais vérifier par quelqu'un."
    return text


# ---------------- medicaments ----------------
def parse_expiry(s):
    """Retourne (annee, mois, jour|None) ou None."""
    m = re.search(r"(?:(\d{1,2})[/.\-])?(\d{1,2})[/.\-](\d{2,4})", s or "")
    if not m:
        return None
    day = int(m.group(1)) if m.group(1) else None
    month, year = int(m.group(2)), int(m.group(3))
    if year < 100:
        year += 2000
    if not 1 <= month <= 12:
        return None
    return year, month, day


def say_expiry(s):
    p = parse_expiry(s)
    if not p:
        return str(s)
    y, m, d = p
    return f"{str(d) + ' ' if d else ''}{MOIS[m - 1]} {y}"


def is_expired(p):
    y, m, d = p
    today = datetime.date.today()
    if d:
        try:
            return datetime.date(y, m, d) < today
        except ValueError:
            return False
    return (y, m) < (today.year, today.month)  # valide jusqu'a la fin du mois


def sentence_meds(data):
    nom, dosage = data.get("nom"), data.get("dosage")
    pos, exp = data.get("posologie"), data.get("expiration")
    if not any([nom, dosage, pos, exp]):
        remark = str(data.get("remarque") or "").strip()
        return ("Je n'arrive pas à lire le médicament. "
                + (remark + "." if remark else "Rapproche la boîte et éclaire-la."))
    parts = []
    parts.append(f"Médicament : {nom}." if nom else "Je ne lis pas le nom.")
    if dosage:
        parts.append(f"Dosage : {dosage}.")
    if pos:
        parts.append(f"Posologie écrite : {pos}.")
    else:
        parts.append("Posologie non visible.")
    if exp:
        parts.append(f"Date d'expiration : {say_expiry(exp)}.")
        p = parse_expiry(exp)
        if p and is_expired(p):
            parts.append("Attention, ce médicament semble périmé.")
    else:
        parts.append("Date d'expiration non visible.")
    parts.append("En cas de doute, demande à un pharmacien.")
    return " ".join(parts)


# ---------------- boucle principale ----------------
def run(mode):
    img = capture(save_as="object.jpg")
    prompt = PROMPT_BILLETS if mode == "b" else PROMPT_MEDS
    raw = ask_gemini([image_part(img, 95)], prompt, json_mode=True, temperature=0)
    data = parse_json(raw)
    print(data)
    return sentence_billets(data) if mode == "b" else sentence_meds(data)


def main():
    if not GEMINI_API_KEY:
        print('Definis d\'abord la cle : $env:GEMINI_API_KEY="ta_cle"')
        return
    print("b = billets | m = médicament | r = répéter | q = quitter")
    last = ""
    while True:
        cmd = input("\n> ").strip().lower()
        if cmd == "q":
            break
        if cmd == "r":
            speak(last) if last else print("(rien a repeter)")
            continue
        if cmd not in ("b", "m"):
            print("Tape b, m, r ou q.")
            continue
        try:
            speak("Analyse en cours.", "fr")
            last = run(cmd)
        except Exception as e:
            print("Erreur :", e)
            speak("Je n'ai pas pu analyser l'image.", "fr", urgent=True)
            continue
        print(last)
        log_event("billet" if cmd == "b" else "medicament", last, "object.jpg")
        speak(last)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nArret.")
