"""
LOCAL REMOTE FTX-1 — vérification avant une soirée d'essai.
Lancer :  double-clic sur installer.bat (le fait à la fin), ou  <python du projet> verifier.py

Contrôle : version de Python, bibliothèques, décodeur FT8 (vrai test d'encodage + décodage),
WSJT-X (jt9) si présent, horloge NTP, cartes son, ports COM, certificats et mot de passe.
Ne touche PAS au poste (aucune commande CAT, aucune émission).
"""
import importlib
import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
IS_WINDOWS = os.name == "nt"
HOSTAPI = os.environ.get("FTX_AUDIO_HOSTAPI") or ("MME" if IS_WINDOWS else "ALSA")
sys.path.insert(0, str(BASE))
import platform_util  # noqa: E402
platform_util.prepare_audio_env()      # Linux : avant sounddevice
res = {"ok": 0, "warn": 0, "bad": 0}


def ok(msg):
    res["ok"] += 1
    print(f"  [OK]        {msg}")


def warn(msg):
    res["warn"] += 1
    print(f"  [ATTENTION] {msg}")


def bad(msg):
    res["bad"] += 1
    print(f"  [PROBLÈME]  {msg}")


def section(t):
    print(f"\n--- {t} ---")


settings = {}
try:
    settings = json.loads((BASE / "settings.json").read_text(encoding="utf-8"))
except Exception:
    pass
f8 = settings.get("ft8", {})

section("Python")
v = sys.version_info
if (3, 11) <= (v.major, v.minor) <= (3, 14):
    ok(f"Python {v.major}.{v.minor}.{v.micro} ({sys.executable})")
else:
    bad(f"Python {v.major}.{v.minor} : ft8lib n'existe que pour 3.11 à 3.14 — lancez le serveur avec "
        + ("lancer.bat" if IS_WINDOWS else "lancer.sh / le service ftx1"))

section("Bibliothèques")
for mod, pip in [("fastapi", "fastapi"), ("uvicorn", "uvicorn"), ("aiortc", "aiortc"), ("av", "av"),
                 ("numpy", "numpy"), ("sounddevice", "sounddevice"), ("serial", "pyserial"), ("ft8lib", "ft8lib")]:
    try:
        m = importlib.import_module(mod)
        ok(f"{pip} {getattr(m, '__version__', '')}".strip())
    except Exception as e:
        bad(f"{pip} manquant ({e.__class__.__name__}) — relancez installer.bat")

section("Décodeur FT8 (test réel : encodage puis décodage)")
try:
    import numpy as np
    import ft8_engine as F
    import ft8_tx
    fs = 48000
    sig = np.zeros(15 * fs)
    tests = [("CQ K1ABC FN42", 1000, 1.0), ("F4ABC K1ABC R-07", 1500, 0.3), ("K1ABC DL1ABC JO62", 2200, 0.12)]
    for m, f, a in tests:
        x = ft8_tx.build_audio(m, f, fs)
        sig[int(0.5 * fs):int(0.5 * fs) + len(x)] += a * x
    sig += np.random.default_rng(1).normal(0, 0.5, len(sig))
    a12 = F.decimate_48k_to_12k(sig.astype(np.float32))
    ok("encodeur FT8 interne (émission)")
    try:
        t0 = time.time()
        found = F.decode_with_ft8lib(a12)
        dt = time.time() - t0
        got = {d["msg"] for d in found}
        n = sum(m in got for m, _, _ in tests)
        if n == len(tests):
            ok(f"ft8lib décode {n}/{len(tests)} signaux en {dt:.1f} s")
        elif n:
            warn(f"ft8lib ne décode que {n}/{len(tests)} signaux ({got})")
        else:
            bad(f"ft8lib ne décode rien : {found!r}")
        if dt > 6:
            warn("décodage lent (> 6 s) : PC chargé ? essayez le moteur WSJT-X (jt9)")
    except Exception as e:
        bad(f"ft8lib : {e.__class__.__name__}: {e}")
    jt9 = F.find_jt9(f8.get("jt9_path", ""))
    if jt9:
        try:
            t0 = time.time()
            found = F.decode_with_jt9(a12, jt9, time.time())
            got = {d["msg"] for d in found}
            n = sum(m in got for m, _, _ in tests)
            (ok if n else warn)(f"WSJT-X jt9 ({jt9}) : {n}/{len(tests)} décodés en {time.time() - t0:.1f} s")
        except Exception as e:
            warn(f"WSJT-X jt9 trouvé mais erreur : {e}")
    else:
        print("  [info]      WSJT-X (jt9.exe) non trouvé — pas nécessaire si ft8lib marche")
except Exception as e:
    bad(f"test FT8 impossible : {e.__class__.__name__}: {e}")

section("Horloge")
try:
    import ft8_engine as F
    off, rtt = F.sntp_query("ch.pool.ntp.org")
    if abs(off) < 0.5:
        ok(f"heure du PC juste à {off:+.3f} s (NTP, aller-retour {rtt * 1000:.0f} ms)")
    else:
        warn(f"heure du PC décalée de {off:+.2f} s : le logiciel corrige tout seul, mais réglez l'heure Windows")
except Exception as e:
    warn(f"NTP injoignable ({e}) : vérifiez l'heure de Windows (le FT8 demande moins de 1 s d'écart)")

section("Cartes son (le FTX-1 s'appelle en général « USB Audio CODEC »)")
try:
    import sounddevice as sd
    apis = sd.query_hostapis()
    found_codec = False
    for i, d in enumerate(sd.query_devices()):
        if HOSTAPI not in apis[d["hostapi"]]["name"]:
            continue
        kind = ("entrée " if d["max_input_channels"] else "") + ("sortie" if d["max_output_channels"] else "")
        mark = ""
        if "codec" in d["name"].lower() or "ftx" in d["name"].lower():
            mark, found_codec = "  <== poste ?", True
        print(f"  [{i:2d}] {kind:<14} {d['name']}{mark}")
    if found_codec:
        ok("carte son USB du poste visible")
    else:
        warn("pas de « USB Audio CODEC » : câble USB branché et poste allumé ?"
             + ("" if IS_WINDOWS else " (Linux : « aplay -l » doit lister la carte du poste)"))
except Exception as e:
    bad(f"cartes son illisibles : {e}")

section("Ports série (COM / ttyUSB)")
try:
    from serial.tools import list_ports
    ports = list(list_ports.comports())
    for p in ports:
        print(f"  {p.device:<6} {p.description}")
    if IS_WINDOWS:
        want = settings.get("com_port") or os.environ.get("FTX_PORT") or "COM5"
        present = any(p.device == want for p in ports)
    else:
        try:
            from platform_util import detect_cat_port   # même détection que le serveur
        except Exception:
            detect_cat_port = lambda: "/dev/ttyUSB0"
        want = os.environ.get("FTX_PORT") or detect_cat_port()   # essaie chaque port (le service doit être arrêté)
        present = Path(want).exists()
        if present and not os.access(want, os.R_OK | os.W_OK):
            bad(f"{want} : accès refusé — ajoutez-vous au groupe dialout (installer.sh le fait), puis reconnectez-vous")
    (ok if present else warn)(f"port CAT {want} " + ("présent" if present else "absent (poste éteint / câble ?)"))
except Exception as e:
    warn(f"ports COM illisibles : {e}")

section("Sécurité")
if (BASE / "cert.pem").exists() and (BASE / "key.pem").exists():
    ok("certificats HTTPS présents (micro du téléphone autorisé)")
else:
    warn("cert.pem / key.pem absents : le navigateur refusera le micro hors du PC")
if os.environ.get("REMOTE_TOKEN"):
    ok("mot de passe REMOTE_TOKEN défini")
else:
    warn("pas de mot de passe : toute personne sur le réseau peut ouvrir la page (voir lancer.bat)")

print(f"\n=== Bilan : {res['ok']} OK, {res['warn']} attention, {res['bad']} problème(s) ===")
if res["bad"]:
    print("Copiez ce texte et envoyez-le pour diagnostic.")
