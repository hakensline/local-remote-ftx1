"""
Repère le réglage « HF ANT SELECT » (ANT1 / ANT2) dans les menus du FTX-1 — LECTURE SEULE.
Serveur arrêté (port COM libre) :
    python test_antenne.py          (port détecté automatiquement)
    python test_antenne.py COM7
Lance-le une fois sur ANT 1, change d'antenne sur le poste (FUNC → ANT), puis relance-le.
"""
import sys
import time
import serial

sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__file__), "..", "ftx1"))
try:
    from platform_util import detect_cat_port      # COM5 sous Windows, détection du FTX-1 sous Linux
except ImportError:
    detect_cat_port = lambda: "COM5"
PORT = sys.argv[1] if len(sys.argv) > 1 else detect_cat_port()
ser = serial.Serial(PORT, 38400, timeout=0.3)


def cat(cmd: str) -> str:
    ser.reset_input_buffer()
    ser.write(f"{cmd};".encode("ascii"))
    rep = ser.read_until(b";").decode("ascii", errors="ignore")
    time.sleep(0.1)
    return rep


print(f"Port {PORT} — menu OPERATION SETTING → OPTION (EX 03 07 xx)")
for item in range(1, 11):
    cmd = f"EX0307{item:02d}"
    print(f"  {cmd + ';':12s} -> {cat(cmd) or '(pas de réponse)'}")
ser.close()
print("\nCopie ce texte, change d'antenne sur le poste, relance et renvoie les deux résultats.")
