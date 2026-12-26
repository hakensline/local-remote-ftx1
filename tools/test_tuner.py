"""
Test du tuner du FTX-1 par CAT — à lancer serveur ARRÊTÉ (le port COM doit être libre).
    python test_tuner.py            (port détecté automatiquement)
    python test_tuner.py COM7
N'émet rien : ne lance PAS d'accord, se contente d'interroger le poste et d'allumer/éteindre le tuner.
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
    print(f"  {cmd + ';':10s} -> {rep or '(pas de réponse)'}")
    time.sleep(0.15)
    return rep


print(f"Port {PORT}\n--- Identification ---")
cat("ID")      # modèle du poste
cat("FA")      # fréquence actuelle (le tuner ne marche qu'en HF et 50 MHz)
cat("PC")      # puissance (le 1er chiffre indique la version du poste)

print("--- État du tuner ---")
cat("AC")

print("--- Tuner interne (P1 = 0) ---")
cat("AC001")   # ON
cat("AC")
cat("AC000")   # OFF
cat("AC")

print("--- Tuner externe (P1 = 1) ---")
cat("AC101")
cat("AC")
cat("AC100")

ser.close()
print("\nCopie tout ce texte et renvoie-le.")
