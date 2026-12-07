"""
Agent specialise "produits" : reconnait n'importe quel produit (alimentaire,
medicament, cosmetique, entretien, electronique, vetement, livre, outil...)
et donne ses details, sans rien inventer.

Comment il travaille (pipeline) :
  1. photo(s) du produit (face avant, face arriere, code-barres...)
  2. code-barres lu EN LOCAL (pyzbar ou OpenCV) + controle de la cle EAN
  3. Gemini extrait les informations ECRITES sur l'emballage (JSON, temp. 0) ;
     tout champ illisible = null
  4. si code-barres valide : recherche Open Food Facts (produits alimentaires
     et cosmetiques) pour completer ; ces champs sont annonces comme
     "selon la base de donnees", jamais melanges avec ce qui est lu
  5. resume vocal court, puis details et questions de suivi a la demande

Commandes :
  ENTREE      : scanner un NOUVEAU produit
  + ENTREE    : ajouter une autre vue du MEME produit (face arriere, etc.)
  d + ENTREE  : details (ingredients, allergenes, nutrition, mode d'emploi...)
  ? + ENTREE  : poser une question (tapee) sur le produit
  v + ENTREE  : poser une question a voix haute
  r + ENTREE  : repeter le resume
  q + ENTREE  : quitter

Installation (en plus de vision_common.py) :
  pip install pyzbar          (optionnel ; sinon OpenCV >= 4.8 lit les codes)
  pip install sounddevice     (seulement pour la commande v)
"""
import re
import time

import cv2
import requests

from currency_meds_reader import is_expired, parse_expiry, say_expiry
from vision_common import (GEMINI_API_KEY, ask_gemini, capture, image_part,
                           internet_ok, log_event, parse_json, speak)

MAX_VIEWS = 3
OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{code}.json"
OFF_FIELDS = ("product_name,brands,quantity,ingredients_text,allergens_tags,"
              "nutriscore_grade,labels,countries")

CATEGORIES = {
    "alimentaire": "Produit alimentaire", "boisson": "Boisson",
    "medicament": "Médicament", "cosmetique": "Produit cosmétique",
    "entretien": "Produit d'entretien", "electronique": "Appareil électronique",
    "vetement": "Vêtement", "livre": "Livre ou papeterie", "outil": "Outil",
    "autre": "Produit", "inconnu": "Produit",
}

PROMPT = (
    "Tu es l'agent 'produits' d'une personne non voyante. Analyse la ou les "
    "photos d'UN produit et extrais ses informations. Regles strictes :\n"
    "- Copie EXACTEMENT ce qui est ECRIT sur l'emballage. Si une information "
    "n'est pas clairement lisible sur les photos, mets null (ou liste vide). "
    "N'invente, ne complete et ne deduis JAMAIS : ni ingredients, ni prix, ni "
    "date, ni dosage, ni code-barres, meme si le produit te semble connu.\n"
    "- Ignore les slogans marketing. Ne traduis pas les textes copies.\n"
    "- Tu peux identifier la categorie et le type de produit d'apres son "
    "apparence ; dans ce cas mets certitude_identification a moyenne ou faible.\n"
    "- date_expiration : seulement une date precedee de EXP, Exp, A consommer "
    "avant, DLC, DLUO, Peremption ou equivalent, jamais une date de fabrication.\n"
    "- code_barres : uniquement si TOUS les chiffres sont lisibles.\n"
    "- infos_manquantes : ce que l'utilisateur doit montrer pour en savoir plus "
    '(ex : "face arriere pour les ingredients", "code-barres").\n'
    "JSON exact :\n"
    '{"produit_visible": true, "categorie": "alimentaire|boisson|medicament|'
    'cosmetique|entretien|electronique|vetement|livre|outil|autre|inconnu", '
    '"nom": null, "marque": null, "variante": null, "quantite": null, '
    '"prix": null, "date_expiration": null, "code_barres": null, '
    '"ingredients": null, "allergenes": [], "nutrition": null, '
    '"mode_emploi": null, "avertissements": null, "certifications": [], '
    '"origine": null, "description_visuelle": "", '
    '"certitude_identification": "haute|moyenne|faible", '
    '"infos_manquantes": [], "remarque": ""}\n'
    "Aucun produit visible : produit_visible false, le reste null ou vide."
)

state = {"views": [], "product": None, "sources": {}, "summary": ""}


# ---------------- code-barres ----------------
def ean_ok(code):
    """Controle de la cle (EAN-8, UPC-A 12, EAN-13) : elimine les chiffres inventes."""
    if not (code.isdigit() and len(code) in (8, 12, 13)):
        return False
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def decode_barcodes(img):
    codes = []
    try:
        from pyzbar.pyzbar import decode
        codes += [b.data.decode("ascii", "ignore") for b in decode(img)]
    except Exception:
        pass
    if not codes:
        try:
            det = cv2.barcode.BarcodeDetector()
            res = (det.detectAndDecodeWithType(img)
                   if hasattr(det, "detectAndDecodeWithType") else det.detectAndDecode(img))
            infos = res[1] if len(res) > 1 else ()
            codes += [infos] if isinstance(infos, str) else list(infos or [])
        except Exception:
            pass
    return [c for c in dict.fromkeys(codes) if ean_ok(c)]


# ---------------- Open Food Facts ----------------
def lookup_off(code):
    try:
        r = requests.get(OFF_URL.format(code=code), params={"fields": OFF_FIELDS},
                         headers={"User-Agent": "VisionAssistant/1.0 (student project)"},
                         timeout=8)
        data = r.json()
        return data.get("product") if data.get("status") == 1 else None
    except Exception:
        return None


def merge_off(product, off):
    """Complete les champs vides avec la base ; note la source de chacun."""
    sources = {}
    pairs = {
        "nom": off.get("product_name"), "marque": off.get("brands"),
        "quantite": off.get("quantity"), "ingredients": off.get("ingredients_text"),
    }
    for key, val in pairs.items():
        if val and not product.get(key):
            product[key] = str(val).strip()
            sources[key] = "base"
    tags = [t.split(":", 1)[-1].replace("-", " ") for t in off.get("allergens_tags", [])]
    if tags and not product.get("allergenes"):
        product["allergenes"] = tags
        sources["allergenes"] = "base"
    if off.get("nutriscore_grade"):
        product["nutriscore"] = off["nutriscore_grade"].upper()
        sources["nutriscore"] = "base"
    return sources


# ---------------- analyse ----------------
def analyze(views):
    parts = [image_part(v, 95) for v in views]
    local = []
    for v in views:
        local += decode_barcodes(v)
    local = list(dict.fromkeys(local))

    extra = (f"\nCode-barres decode localement : {local[0]}." if local else "")
    raw = ask_gemini(parts, PROMPT + extra, json_mode=True, temperature=0)
    product = parse_json(raw)

    # code-barres : le decodage local prime ; celui lu par Gemini doit avoir une cle valide
    code = local[0] if local else None
    if not code:
        read = re.sub(r"\D", "", str(product.get("code_barres") or ""))
        code = read if ean_ok(read) else None
    product["code_barres"] = code

    sources = {}
    if code and internet_ok():
        off = lookup_off(code)
        if off:
            sources = merge_off(product, off)
        else:
            product["remarque"] = (product.get("remarque") or "") + " Code-barres absent de la base."
    return product, sources


# ---------------- phrases (construites par le code) ----------------
def say_list(items):
    return ", ".join(str(i) for i in items if i)


def short_summary(p, sources):
    if not p.get("produit_visible", True) and not p.get("nom"):
        return "Je ne vois pas de produit. Pose-le devant la caméra, bien éclairé."
    cat = CATEGORIES.get(p.get("categorie"), "Produit")
    nom = p.get("nom")
    if not nom and p.get("description_visuelle"):
        head = f"{cat} : {p['description_visuelle'].rstrip('.')}"
    elif nom:
        head = f"{cat} : {nom}"
        if p.get("marque"):
            head += f", marque {p['marque']}"
        if p.get("variante"):
            head += f", {p['variante']}"
        if p.get("quantite"):
            head += f", {p['quantite']}"
    else:
        return "Je n'arrive pas à identifier ce produit. Montre l'étiquette de face."
    parts = [head + "."]
    if p.get("prix"):
        parts.append(f"Prix affiché : {p['prix']}.")
    exp = p.get("date_expiration")
    if exp:
        parts.append(f"Date indiquée : {say_expiry(exp)}.")
        d = parse_expiry(exp)
        if d and is_expired(d):
            parts.append("Attention, la date est dépassée.")
    if p.get("certitude_identification") == "faible":
        parts.append("Je ne suis pas sûr de cette identification.")
    if sources:
        parts.append("Certaines informations viennent de la base Open Food Facts.")
    missing = [m for m in (p.get("infos_manquantes") or []) if m]
    if missing:
        parts.append("Pour plus de détails, montre : " + say_list(missing[:2]) + ".")
    parts.append("Tape d pour les détails.")
    return " ".join(parts)


def details_text(p, sources):
    def tag(key):
        return " (selon la base de données)" if sources.get(key) == "base" else ""

    lines = []
    if p.get("ingredients"):
        lines.append(f"Ingrédients{tag('ingredients')} : {p['ingredients']}.")
    if p.get("allergenes"):
        lines.append(f"Allergènes indiqués{tag('allergenes')} : {say_list(p['allergenes'])}.")
    if p.get("nutriscore"):
        lines.append(f"Nutri-Score (base de données) : {p['nutriscore']}.")
    if p.get("nutrition"):
        lines.append(f"Valeurs nutritionnelles : {p['nutrition']}.")
    if p.get("mode_emploi"):
        lines.append(f"Mode d'emploi : {p['mode_emploi']}.")
    if p.get("avertissements"):
        lines.append(f"Avertissements : {p['avertissements']}.")
    if p.get("certifications"):
        lines.append(f"Mentions : {say_list(p['certifications'])}.")
    if p.get("origine"):
        lines.append(f"Origine : {p['origine']}.")
    if p.get("code_barres"):
        lines.append(f"Code-barres : {' '.join(p['code_barres'])}.")
    if not lines:
        return ("Aucun détail lisible pour l'instant. Montre la face arrière "
                "avec l'étiquette, puis tape + et entrée.")
    lines.append("En cas d'allergie ou de doute, fais vérifier l'étiquette par une personne de confiance.")
    return " ".join(lines)


# ---------------- questions de suivi ----------------
RISK_RE = re.compile(r"allerg|gluten|lactose|arachide|noix|oeuf|œuf|soja|poisson|porc|"
                     r"alcool|halal|vegan|végétarien|enceinte|dose|poso|enfant", re.I)


def follow_up(question=None, audio=None):
    from google.genai import types

    parts = [image_part(v, 92) for v in state["views"]]
    src = "La question est dans l'enregistrement audio."
    if audio:
        parts.append(types.Part.from_bytes(data=audio, mime_type="audio/wav"))
    else:
        src = f"Question : {question}"
    context = {k: v for k, v in state["product"].items() if v not in (None, "", [])}
    prompt = (
        "Tu aides une personne non voyante a propos d'un produit. "
        f"Informations deja extraites (JSON) : {context}\n{src}\n"
        "Reponds en 1 ou 2 phrases courtes, dans la langue de la question, en "
        "te basant UNIQUEMENT sur ces informations et sur les photos. Si "
        "l'information n'est pas ecrite ou pas lisible, dis-le et propose de "
        "montrer la bonne face. Ne devine jamais. Pas de symboles ni markdown."
    )
    answer = ask_gemini(parts, prompt, temperature=0)
    if audio or (question and RISK_RE.search(question)):
        answer += " Vérifie l'étiquette avec une personne de confiance en cas d'allergie ou de doute."
    return answer


# ---------------- boucle principale ----------------
def scan(new=True):
    if new:
        state.update(views=[], product=None, sources={})
    if len(state["views"]) >= MAX_VIEWS:
        speak(f"Déjà {MAX_VIEWS} vues. Tape entrée pour un nouveau produit.", "fr")
        return
    speak("Analyse en cours.", "fr")
    t0 = time.time()
    img = capture(save_as="product.jpg")
    state["views"].append(img)
    product, sources = analyze(state["views"])
    state.update(product=product, sources=sources)
    state["summary"] = short_summary(product, sources)
    print(product)
    print(f"({time.time() - t0:.1f} s)")
    print(state["summary"])
    log_event("produit", state["summary"], "product.jpg")
    speak(state["summary"])


def main():
    if not GEMINI_API_KEY:
        print('Definis d\'abord la cle : $env:GEMINI_API_KEY="ta_cle"')
        return
    print("ENTREE = nouveau produit | + = autre vue | d = details | ? = question | "
          "v = question vocale | r = repeter | q = quitter")
    while True:
        cmd = input("\n> ").strip().lower()
        if cmd == "q":
            break
        try:
            if cmd in ("", "n"):
                scan(new=True)
            elif cmd == "+":
                if state["product"] is None:
                    print("(scanne d'abord un produit)")
                else:
                    scan(new=False)
            elif cmd == "d":
                if state["product"] is None:
                    print("(scanne d'abord un produit)")
                    continue
                text = details_text(state["product"], state["sources"])
                print(text)
                speak(text)
            elif cmd == "r":
                speak(state["summary"] or "Rien à répéter.")
            elif cmd in ("?", "v"):
                if state["product"] is None:
                    print("(scanne d'abord un produit)")
                    continue
                if cmd == "v":
                    from visual_qa import record_question
                    speak("Je t'écoute.", "fr")
                    audio = record_question()
                    answer = follow_up(audio=audio) if audio else "Je n'ai rien entendu."
                else:
                    q = input("Question : ").strip()
                    if not q:
                        continue
                    answer = follow_up(question=q)
                print(answer)
                speak(answer)
        except Exception as e:
            print("Erreur :", e)
            speak("Je n'ai pas pu analyser le produit.", "fr", urgent=True)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nArret.")