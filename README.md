<img src="docs/icone.png" width="96" align="right" alt="">

# 📻 LOCAL REMOTE FTX-1

[![Téléchargements](https://img.shields.io/github/downloads/hakensline/local-remote-ftx1/total?label=t%C3%A9l%C3%A9chargements&color=00aa66)](../../releases)
[![Dernière version](https://img.shields.io/github/v/release/hakensline/local-remote-ftx1?label=version&color=00aa66)](../../releases/latest)
[![Fabrication](https://github.com/hakensline/local-remote-ftx1/actions/workflows/fabrication.yml/badge.svg)](../../actions/workflows/fabrication.yml)
[![Licence GPL-3.0](https://img.shields.io/badge/licence-GPL--3.0-blue)](LICENSE)

**Télécommande web pour le Yaesu FTX-1** : pilotez votre poste depuis un navigateur (PC, tablette, téléphone),
avec le son en direct, le FT8 intégré (réception, émission, QSO automatiques), le SSTV, PSK Reporter et un journal ADIF.
Fonctionne sous **Windows** et **Linux**. Aucun logiciel à installer sur le téléphone : une simple page web.

> *English summary at the bottom of this page.*

![Onglet FT8](docs/apercu-ft8.png)

---

## Ce que ça fait

**Radio**
- Fréquence, mode, bandes, mémoires, scan, verrouillage, puissance, gain micro, squelch, S-mètre, TOS
- Son du poste dans le navigateur (WebRTC) et micro du téléphone ou du casque pour parler (PTT)
- Squelch automatique (ASC), choix de l'antenne (ANT 1 / ANT 2), tuner (OFF / ON / TUNE avec TOS affiché)
- Canaux CB en écoute

**FT8, sans WSJT-X** (disposition inspirée de [Costas](https://costasdigi.com/))
- Décodage avec [ft8lib](https://pypi.org/project/ft8lib/) (ou WSJT-X/jt9 en option), chute d'eau, heure synchronisée par NTP
- Émission : encodeur FT8 intégré, **appel en un clic**, enchaînement automatique du QSO (rapport, R-rapport, RR73, 73)
- **Appel CQ** et **Auto-call** (station la plus forte ou la plus lointaine), nombre d'essais, arrêt après X min ou X QSO
- Chien de garde réglable, bandeau ON AIR, touche **Échap = arrêt immédiat**
- **Journal ADIF** automatique, triable, recherche, carte des QSO, envoi des réceptions à **PSK Reporter**

**SSTV** : réception et émission (Martin, Scottie, Robot 36, PD120)

**Sécurité**
- Émission **uniquement depuis le réseau local**, et seulement sur les bandes autorisées (tableau réglable)
- Coupure automatique : TOS trop élevé, temps d'émission maximum, perte de la connexion, carte son muette
- Accès depuis Internet **désactivé par défaut**, avec mot de passe (stocké chiffré) et en **écoute seule**

![Journal des QSO](docs/apercu-journal.png)

---


## Langues / Languages

Interface en français, English, Deutsch, Italiano, Español, Português (sélecteur en haut à droite). Les traductions sont dans `ftx1/traductions.tsv` : corrections bienvenues.

## ⚠️ Avant d'émettre

Vous êtes seul responsable de votre station. Par défaut, le logiciel n'autorise l'émission que sur les bandes
de la **licence suisse HB3** (160 m, 80 m, 15 m, 10 m, 2 m, 70 cm). **Adaptez ce tableau à votre licence**
(voir [Réglages](#réglages)) avant d'émettre. L'émission à distance par Internet n'est pas proposée.

---

## Installation

### Windows : la version prête à l'emploi (.exe)
1. Téléchargez **`ftx1-windows.zip`** dans la page **[Releases](../../releases)**.
2. Dézippez-le où vous voulez (par exemple `C:\FTX-1`).
3. Branchez le FTX-1 en USB, puis double-cliquez sur **`ftx1.exe`**. La page s'ouvre toute seule.
   - Au premier lancement, le navigateur avertit « connexion non privée » : c'est normal (certificat créé sur votre PC).
     Cliquez sur *Paramètres avancés → Continuer*.
   - Windows SmartScreen peut prévenir que le programme est inconnu : *Informations complémentaires → Exécuter quand même*.

Vos réglages (`settings.json`), votre journal (`ft8_log.adi`) et le certificat sont créés **à côté de `ftx1.exe`**.

### Windows : depuis le code
Python 3.11 à 3.14, puis dans le dossier `ftx1` : double-clic sur **`installer.bat`**, ensuite **`lancer.bat`**.

### Linux (Debian, Ubuntu, Mint, Raspberry Pi OS…)
```bash
git clone https://github.com/<votre-compte>/<ce-depot>.git
cd <ce-depot>/ftx1
bash installer.sh
```
Le script installe tout, crée le service `ftx1` (démarrage automatique) et vérifie l'installation.
Détails et dépannage : [`ftx1/LISEZMOI-LINUX.txt`](ftx1/LISEZMOI-LINUX.txt).

### Ouvrir la page
Depuis n'importe quel appareil du réseau : **`https://<adresse-du-PC>:8000`**

---

## Premiers pas
1. **Réglages → Port CAT** : choisissez le port du poste (Windows : COM5 en général ; Linux : détection automatique), vitesse 38400.
2. **Réglages → Audio** : la carte son du poste (« USB Audio CODEC ») pour la réception et l'émission.
3. **Réglages → Décodeur FT8** : votre **indicatif** et votre **locator**.
4. Onglet **FT8** → *Démarrer*, puis *Appel CQ* ou *Auto-call*.

Un contrôle complet (bibliothèques, décodeur FT8, heure, cartes son, port série) : `python verifier.py`.

## Réglages
Tout se règle dans la page. Quelques réglages avancés se mettent dans `settings.json` (créé au premier lancement) :

```json
{
  "tx_bands": [[1810000, 2000000, 100], [3500000, 3800000, 100], [21000000, 21450000, 100],
               [28000000, 29700000, 100], [144000000, 146000000, 50], [430000000, 440000000, 50]]
}
```
`tx_bands` : bandes où l'émission est permise, `[début en Hz, fin en Hz, puissance max en W]`.
Variables d'environnement utiles : `FTX_PORT` (port CAT forcé), `FTX_BAUD`, `REMOTE_TOKEN` (mot de passe aussi en local).

## Accès depuis l'extérieur
Le plus simple et le plus sûr : **[Tailscale](https://tailscale.com/)** (aucun port à ouvrir sur la box).
Sinon : *Réglages → Accès depuis Internet*, choisissez un mot de passe, et passez de préférence par un reverse proxy
HTTPS (port 443). L'émission reste toujours réservée au réseau local.

## Fabriquer l'.exe soi-même
```bash
pip install -r ftx1/requirements.txt pyinstaller
pyinstaller ftx1.spec          # résultat : dist/ftx1/
dist/ftx1/ftx1 --check         # contrôle
```
Sur GitHub, l'`.exe` est fabriqué automatiquement : changez le numéro dans le fichier `VERSION`, et la release
correspondante est créée avec `ftx1-windows.zip` (voir `.github/workflows/fabrication.yml`).

## Outils de diagnostic
`tools/test_tuner.py` et `tools/test_antenne.py` : interrogent le poste par CAT (serveur arrêté) pour vérifier tuner et antenne.

---

## Crédits
- Constantes et algorithme de l'encodeur FT8 : **[ft8_lib](https://github.com/kgoba/ft8_lib)** de Kārlis Goba (licence MIT)
- Décodeur FT8 : **[ft8lib](https://github.com/1vers1on/ft8lib)** (GPL-3.0) ; option **[WSJT-X](https://wsjt.sourceforge.io/)** (jt9)
- Inspiration de l'écran FT8 : **[Costas](https://github.com/somedudenamedtony/costas)**
- Réceptions publiées sur **[PSK Reporter](https://pskreporter.info/)** ; cartes **[Leaflet](https://leafletjs.com/)** et © contributeurs **[OpenStreetMap](https://www.openstreetmap.org/)**
- Serveur : FastAPI, Uvicorn, aiortc, sounddevice (PortAudio), pyserial, NumPy

## Auteurs
Conçu et testé sur l'air par **HB3YQQ**, développé à deux avec **Claude** (l'assistant IA d'Anthropic) :
idées, essais avec le vrai poste et retours de HB3YQQ, code écrit et vérifié ensemble au fil des versions.

Projet personnel, sans lien avec Yaesu. Utilisation à vos risques.

## Licence
**GNU GPL v3** — voir [`LICENSE`](LICENSE). Vous pouvez utiliser, modifier et partager ce logiciel,
à condition de partager vos modifications sous la même licence.

---

## English summary
**LOCAL REMOTE FTX-1** is a web remote control for the **Yaesu FTX-1** (Windows & Linux): rig control over CAT,
live audio in the browser (WebRTC) with PTT from a phone or headset, built-in **FT8** (decode with ft8lib,
built-in encoder, one-click calling, automatic QSO sequencing, CQ / auto-call, ADIF log, PSK Reporter, QSO map),
SSTV RX/TX, antenna and tuner control. Designed and tested on the air by HB3YQQ, developed together with Claude (Anthropic's AI assistant). Transmit is **local network only** and limited to the configured bands
(default: Swiss HB3 licence — **adapt `tx_bands` to your own licence**). Download `ftx1-windows.zip` from
*Releases*, or run `bash installer.sh` on Linux. The interface is in French. Licence: GPL-3.0.
