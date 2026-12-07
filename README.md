# SmartCane : assistant d'aide à la mobilité pour personne malvoyante

**Auteur :** Iyed Zarrougui
**Superviseur :** Pr. Lamia Chaari Fourati

Dispositif portable qui signale les obstacles par vibration, détecte les chutes, décrit l'environnement à voix haute, lit les textes, les produits et les billets, et envoie une alerte SOS par Telegram (photo, description, position).

## Fonctionnalités
| Action | Effet |
|---|---|
| Obstacle détecté | Vibration lente (100 à 150 cm), moyenne (50 à 100 cm) ou continue (moins de 50 cm) |
| 1 clic | Description de l'objet + distance |
| 2 clics | Description de la scène |
| 3 clics | Lecture de texte (OCR) |
| Appui long | Alerte SOS Telegram (un nouvel appui l'annule) |
| Chute | Alerte avec la force d'impact (en g) pour estimer la gravité |
| Agent produits | Produits, tickets de caisse, billets, médicaments, étiquettes Carrefour |
| Tableau de bord | Suivi en direct : radar, distance, vibration, alertes |

## Architecture
```
Capteurs, bouton, moteur -> Arduino Uno --USB--> PC (Python) --Internet--> Gemini, voix, Telegram
ESP32-CAM ------------------- Wi-Fi (HTTP) ------^
```
| Dossier | Contenu |
|---|---|
| `arduino/disable/` | Firmware de l'Arduino Uno |
| `arduino/esp32cam/` | Firmware de l'ESP32-CAM (serveur de photos) |
| `python/` | Modules de vision, d'OCR, d'agent produits, SOS et voix |
| `dashboard/` | Tableau de bord interactif (Streamlit) |
| `docs/` | Rapport PDF |

## Matériel
Arduino Uno, ESP32-CAM AI Thinker, capteur HC-SR04, accéléromètre MPU-6050, bouton poussoir, moteur vibrant avec son module, LED, breadboard, câble USB.

## Câblage (Arduino Uno)
| Composant | Broche |
|---|---|
| HC-SR04 TRIG / ECHO | D9 / D10 |
| Module moteur (IN) | D3 |
| Bouton (autre patte à GND) | D2 |
| LED d'alerte | D13 |
| MPU-6050 SDA / SCL | A4 / A5 |
| Alimentation de l'ESP32-CAM | 5V / GND (aucun fil de données) |

## Installation
1. **Arduino Uno :** ouvrir `arduino/disable/disable.ino` dans l'IDE Arduino, choisir la carte *Arduino Uno* et téléverser.
2. **ESP32-CAM :** copier `secrets.example.h` en `secrets.h` et y mettre le Wi-Fi (2,4 GHz). Compiler avec `main.cpp` et les fichiers de l'exemple *CameraWebServer* (carte AI Thinker ESP32-CAM). Noter l'adresse IP affichée à 115200 bauds et la renseigner dans `CAM_IP` (`python/vision_common.py`).
3. **PC :** installer Python 3.12, puis `pip install -r requirements.txt`. Installer Tesseract (fra, ara, eng) pour l'OCR de secours.
4. **Secrets :** copier `setup_env.example.ps1` en `setup_env.ps1`, le remplir (clé Gemini, token Telegram, `TELEGRAM_CHAT_ID`) et l'exécuter une fois. Rouvrir PowerShell ensuite.
5. **Telegram :** créer un bot avec @BotFather et lui écrire un premier message.

## Utilisation
```powershell
python python/emergency.py            # boutons, SOS et chutes
streamlit run dashboard/app.py        # tableau de bord sur http://localhost:8501
```
Un seul programme à la fois peut ouvrir le port COM de l'Arduino : fermez le moniteur série de l'IDE avant de lancer les scripts.

## Sécurité et vie privée
- **Fonctionnement en local :** le firmware, les scripts, le tableau de bord, les photos et l'historique restent sur le PC et le réseau privé. Aucun serveur personnel ni base de données distante.
- **Services externes**, appelés seulement sur action ou alerte : Gemini (analyse des photos), gTTS (voix), Telegram ou WhatsApp (SOS), localisation par adresse IP.
- **Secrets :** jamais dans le code. Ils sont dans des variables d'environnement ; `secrets.h` et `setup_env.ps1` sont ignorés par Git.
- **Données :** images et `history.json` sont exclus du dépôt. Le serveur de la caméra n'a pas de mot de passe : réseau privé uniquement.
- **Limites :** prototype, ne remplace ni la canne blanche ni un service d'urgence. La position par IP est approximative.

## Limites et perspectives
Dépend du PC, du Wi-Fi et d'Internet ; seuils de gravité des chutes à affiner ; GPS à ajouter pour une position fiable ; fonctionnement autonome sans PC et capteur ToF en perspective.
