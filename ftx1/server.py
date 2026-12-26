"""
LOCAL REMOTE FTX-1 — contrôle du Yaesu FTX-1 depuis le navigateur (réseau local & Tailscale)

Lancement :  python server.py
  - si cert.pem et key.pem sont dans le dossier, le serveur démarre en https
    (nécessaire pour utiliser le micro d'un téléphone)
  - variable d'environnement optionnelle REMOTE_TOKEN : mot de passe d'accès
    (l'URL devient https://<ip-du-pc>:8000/?token=XXXX)
"""
import asyncio
import base64
import fractions
import ipaddress
import json
import logging
import math
import os
import sys
import queue
import re
import secrets
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import serial
import serial.tools.list_ports

import platform_util
platform_util.prepare_audio_env()      # Linux : avant sounddevice (serveur de son du bureau)
try:
    import sounddevice as sd
except Exception as _e:                # PortAudio absent, ou serveur de son du bureau introuvable
    _msg = str(_e)
    if "PulseAudio" in _msg or "Pa_Initialize" in _msg or "initializing PortAudio" in _msg:
        print("\nERREUR AUDIO : PortAudio ne trouve pas le serveur de son du bureau (PipeWire / PulseAudio).\n"
              "  • PC avec bureau : ouvrez une session, ou relancez  bash installer.sh  (il l'active au démarrage).\n"
              "  • Serveur sans bureau : installez-en un :  sudo apt install pipewire-pulse wireplumber\n"
              "    puis  bash installer.sh\n"
              f"  Détail : {_msg}\n", file=sys.stderr)
    elif isinstance(_e, OSError):
        print("\nERREUR AUDIO : bibliothèque PortAudio introuvable"
              + ("" if os.name == "nt" else " — sudo apt install libportaudio2") + f"\n  Détail : {_msg}\n", file=sys.stderr)
    raise SystemExit(2)
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from av import AudioFrame, AudioResampler
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response

from ft8_engine import FT8_FREQS, SLOT_S, Clock, Ft8Receiver, ensure_ft8lib
from ft8_qso import Ft8Operator, band_of, parse_adif
from ft8_engine import distance_bearing
from audio_hub import CaptureHub
from platform_util import IS_WINDOWS, detect_cat_port

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------
DEFAULT_BAUD_RATE = int(os.environ.get("FTX_BAUD", "38400"))
DEFAULT_SERIAL_PORT = os.environ.get("FTX_PORT") or detect_cat_port(baud=DEFAULT_BAUD_RATE)
DEFAULT_RX_DEVICE = 3          # Microphone (USB Audio Device)
DEFAULT_TX_DEVICE = 8          # Haut-parleurs (USB Audio Device)
AUDIO_HOSTAPI = os.environ.get("FTX_AUDIO_HOSTAPI") or ("MME" if IS_WINDOWS else "ALSA")  # Windows : "MME" ou "Windows WASAPI"
AUDIO_LATENCY = os.environ.get("FTX_AUDIO_LATENCY", "high")  # "high" (anti-hachures) ou "low"

SAMPLE_RATE = 48000
SAMPLES_PER_FRAME = 960        # 20 ms à 48 kHz
capture_hub = CaptureHub(SAMPLE_RATE, SAMPLES_PER_FRAME, AUDIO_LATENCY)   # une seule capture par carte son
POLL_INTERVAL_S = 0.20

REMOTE_TOKEN = os.environ.get("REMOTE_TOKEN", "")
LOCAL_TX_ONLY = True           # PTT / SSTV TX / TUNE refusés hors réseau local / Tailscale
ALLOW_TAILSCALE_TX = False     # True = autoriser PTT / SSTV TX / TUNE depuis Tailscale (à distance)

# Tuner d'antenne (commande CAT « AC P1 P2 P3 ») :
#   "auto" = repris de la réponse du poste à « AC; » (recommandé)
#   "0" = tuner interne, "1" = tuner externe / type annoncé par le poste
TUNER_P1 = os.environ.get("FTX_TUNER", "auto")

# Choix d'antenne HF/50 MHz (FTX-1 optima) : réglage de menu OPTION → HF ANT SELECT,
# lu et écrit par CAT « EX030704 » (0 = ANT1, 1 = ANT2)
ANT_SELECT_EX = "EX030704"

# ASC : 1.0 = normal, >1 s'ouvre plus facilement, <1 plus strict
ASC_SENSITIVITY = 1.0

# Protections (modifiables dans l'onglet Réglages)
DEFAULT_MAX_TX_SECONDS = 180.0
DEFAULT_MAX_SWR = 2.5
PTT_KEEPALIVE_TIMEOUT_S = 4.0
SWR_TRIP_COUNT = 2             # nb de lectures consécutives au-dessus du seuil avant coupure

POWER_MIN_W = 5
FREQ_MIN_HZ, FREQ_MAX_HZ = 30_000, 470_000_000

# Bandes et puissances autorisées en émission — licence NOVICE HB3 (OFCOM). 11 m : écoute seule.
TX_BANDS = [
    (1_810_000, 2_000_000, 100),       # 160 m
    (3_500_000, 3_800_000, 100),       # 80 m
    (21_000_000, 21_450_000, 100),     # 15 m
    # (26_500_000, 28_000_000, 100),   # 11 m : émission désactivée (écoute seule)
    (28_000_000, 29_700_000, 100),     # 10 m
    (144_000_000, 146_000_000, 50),    # 2 m
    (430_000_000, 440_000_000, 50),    # 70 cm
]

TX_BANDS_DEFAULT_LABEL = "HB3 (Suisse, OFCOM)"   # tableau ci-dessus ; remplaçable dans settings.json → "tx_bands"


def load_tx_bands(raw) -> list | None:
    """settings.json : "tx_bands": [[début_Hz, fin_Hz, puissance_max_W], …]  (votre licence, votre pays)."""
    if not isinstance(raw, list) or not raw:
        return None
    out = []
    for b in raw:
        try:
            lo, hi, w = int(b[0]), int(b[1]), int(b[2])
        except (TypeError, ValueError, IndexError):
            return None
        if not (0 < lo < hi <= 10_000_000_000 and 1 <= w <= 1500):
            return None
        out.append((lo, hi, w))
    return out


# Codes MD0x du FTX-1
MODES = {
    "1": "LSB", "2": "USB", "3": "CW-U", "4": "FM", "5": "AM", "6": "RTTY-L",
    "7": "CW-L", "8": "DATA-L", "9": "RTTY-U", "A": "DATA-FM", "B": "FM-N",
    "C": "DATA-U", "D": "AM-N", "E": "PSK", "F": "DATA-FM-N",
}

ROGER_STYLES = {
    "sweep",
    "sadelta_plus",
    "sadelta_president_3",
    "ec990p",
    "tone1050",
    "tone1450",
    "tone780",
    "double",
    "desc_sweep",
    "triple_pip",
    "chirp_up",
    "echo_tail",
    "warble",
}

ECHO_PROFILES = {
    "sadelta_std",
    "sadelta_plus",
    "ec990p",
}

if getattr(sys, "frozen", False):          # version .exe (PyInstaller)
    RES_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))   # fichiers intégrés (index.html)
    BASE_DIR = Path(sys.executable).resolve().parent                       # réglages, journal, certificat
else:
    RES_DIR = BASE_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = BASE_DIR / "settings.json"
log = logging.getLogger("ftx1")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def resolve_usb_audio_device(preferred_idx: int | None, kind: str) -> int | None:
    """Résout l'index de carte son USB (RX entrée ou TX sortie) sur l'API audio configurée.
    Si preferred_idx est valide et correspond à l'hostapi, le garde ; sinon cherche un périphérique USB."""
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return preferred_idx

    valid_ids = set()
    usb_candidates = []
    for idx, dev in enumerate(devices):
        if AUDIO_HOSTAPI not in hostapis[dev["hostapi"]]["name"]:
            continue
        if kind == "input" and dev["max_input_channels"] > 0:
            valid_ids.add(idx)
            name_l = str(dev["name"]).lower()
            if "usb" in name_l and not any(w in name_l for w in ("webcam", "camera", "ir ")):
                usb_candidates.append(idx)
        elif kind == "output" and dev["max_output_channels"] > 0:
            valid_ids.add(idx)
            name_l = str(dev["name"]).lower()
            if "usb" in name_l:
                usb_candidates.append(idx)

    if preferred_idx is not None and preferred_idx in valid_ids:
        # Si l'index par défaut correspond déjà à un périphérique USB, on le conserve
        dev_name = str(devices[preferred_idx]["name"]).lower()
        if "usb" in dev_name or not usb_candidates:
            return preferred_idx
    if usb_candidates:
        return usb_candidates[0]
    return preferred_idx if preferred_idx in valid_ids else (next(iter(valid_ids)) if valid_ids else preferred_idx)


def band_max_power(freq_hz: int | None) -> int | None:
    """Puissance max autorisée (W) sur cette fréquence, ou None si émission interdite."""
    if freq_hz is None:
        return None
    for lo, hi, max_w in TX_BANDS:
        if lo <= freq_hz <= hi:
            return max_w
    return None


def raw_to_swr(raw: int) -> float | None:
    """Conversion approximative de la lecture RM6 (0-255) en ROS ; None si hors plage."""
    if raw is None or raw < 0 or raw > 255:
        return None
    if raw <= 10:
        return 1.0
    if raw <= 60:
        return 1.0 + (raw / 60.0) * 0.5
    if raw <= 130:
        return 1.5 + ((raw - 60) / 70.0) * 1.0
    return 2.5 + ((raw - 130) / 125.0) * 2.5


def is_local_client(host: str | None) -> bool:
    """Vrai pour 127.x, 10.x, 172.16-31.x, 192.168.x, adresses IPv6 locales et Tailscale si autorisé."""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if is_tailscale(ip):
        return ALLOW_TAILSCALE_TX       # Tailscale = à distance (IPv6 fd7a:… compris, que Python dit « privée »)
    return ip.is_loopback or ip.is_private or ip.is_link_local


TAILSCALE_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def is_tailscale(ip) -> bool:
    return any(ip.version == n.version and ip in n for n in TAILSCALE_NETS)


def is_lan_client(host: str | None) -> bool:
    """Vrai uniquement pour le réseau local de la maison (jamais Tailscale ni Internet)."""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if is_tailscale(ip):
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def build_roger_beep_pcm(style: str = "sweep") -> np.ndarray:
    """Génère le Roger Beep (48 kHz int16)."""
    if style == "sadelta_president_3":
        n_sad = int(SAMPLE_RATE * 0.085)
        n_gap1 = int(SAMPLE_RATE * 0.032)
        n_p1 = int(SAMPLE_RATE * 0.042)
        n_gap2 = int(SAMPLE_RATE * 0.030)
        n_p2 = int(SAMPLE_RATE * 0.052)

        t_sad = np.arange(n_sad, dtype=np.float64) / SAMPLE_RATE
        f_sad = 980.0 + (1260.0 - 980.0) * (t_sad / 0.085)
        bip1_sadelta = np.sin(2.0 * math.pi * np.cumsum(f_sad) / SAMPLE_RATE) * np.hanning(n_sad) * 0.55

        t_p1 = np.arange(n_p1, dtype=np.float64) / SAMPLE_RATE
        bip2_president = np.sin(2.0 * math.pi * 1220.0 * t_p1) * np.hanning(n_p1) * 0.56

        t_p2 = np.arange(n_p2, dtype=np.float64) / SAMPLE_RATE
        f_p2 = 1380.0 + (1560.0 - 1380.0) * (t_p2 / 0.052)
        bip3_president = np.sin(2.0 * math.pi * np.cumsum(f_p2) / SAMPLE_RATE) * np.hanning(n_p2) * 0.58

        wave = np.concatenate((
            bip1_sadelta,
            np.zeros(n_gap1, dtype=np.float64),
            bip2_president,
            np.zeros(n_gap2, dtype=np.float64),
            bip3_president,
        )) * 32767.0
    elif style == "sadelta_plus":
        n1 = int(SAMPLE_RATE * 0.055)
        n_gap = int(SAMPLE_RATE * 0.025)
        n2 = int(SAMPLE_RATE * 0.085)
        n_tail = int(SAMPLE_RATE * 0.140)
        t1 = np.arange(n1, dtype=np.float64) / SAMPLE_RATE
        t2 = np.arange(n2, dtype=np.float64) / SAMPLE_RATE
        f1 = 1020.0 + (1180.0 - 1020.0) * (t1 / 0.055)
        f2 = 1280.0 + (1520.0 - 1280.0) * (t2 / 0.085)
        p1 = np.sin(2.0 * math.pi * np.cumsum(f1) / SAMPLE_RATE) * np.hanning(n1) * 0.56
        p2 = np.sin(2.0 * math.pi * np.cumsum(f2) / SAMPLE_RATE) * np.hanning(n2) * 0.58
        core = np.concatenate((p1, np.zeros(n_gap, dtype=np.float64), p2))
        out = np.zeros(len(core) + n_tail, dtype=np.float64)
        out[:len(core)] += core
        d1 = int(SAMPLE_RATE * 0.065)
        d2 = int(SAMPLE_RATE * 0.130)
        out[d1:d1 + len(core)] += core * 0.34
        out[d2:d2 + len(core)] += core * 0.14
        wave = out * 32767.0
    elif style == "ec990p":
        n_pip = int(SAMPLE_RATE * 0.028)
        n_gap = int(SAMPLE_RATE * 0.020)
        n_hold = int(SAMPLE_RATE * 0.075)
        n_tail = int(SAMPLE_RATE * 0.220)
        env_p = np.hanning(n_pip)
        tp = np.arange(n_pip, dtype=np.float64) / SAMPLE_RATE
        th = np.arange(n_hold, dtype=np.float64) / SAMPLE_RATE
        gap = np.zeros(n_gap, dtype=np.float64)
        b1 = np.sin(2.0 * math.pi * 1150.0 * tp) * env_p * 0.54
        b2 = np.sin(2.0 * math.pi * 1380.0 * tp) * env_p * 0.54
        b3 = np.sin(2.0 * math.pi * 1620.0 * th) * np.hanning(n_hold) * 0.58
        core = np.concatenate((b1, gap, b2, gap, b3))
        out = np.zeros(len(core) + n_tail, dtype=np.float64)
        out[:len(core)] += core
        for k, (ms, att) in enumerate(((85, 0.42), (170, 0.22))):
            off = int(SAMPLE_RATE * (ms / 1000.0))
            end = min(len(out), off + len(core))
            out[off:end] += core[:end - off] * att
        wave = out * 32767.0
    elif style == "tone1050":
        dur_s = 0.10
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        wave = np.sin(2.0 * math.pi * 1050.0 * t) * np.hanning(n) * 0.55 * 32767.0
    elif style == "tone1450":
        dur_s = 0.09
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        wave = np.sin(2.0 * math.pi * 1450.0 * t) * np.hanning(n) * 0.52 * 32767.0
    elif style == "tone780":
        dur_s = 0.12
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        wave = np.sin(2.0 * math.pi * 780.0 * t) * np.hanning(n) * 0.58 * 32767.0
    elif style == "double":
        n_pip = int(SAMPLE_RATE * 0.045)
        n_gap = int(SAMPLE_RATE * 0.035)
        t_pip = np.arange(n_pip, dtype=np.float64) / SAMPLE_RATE
        env_pip = np.hanning(n_pip)
        pip1 = np.sin(2.0 * math.pi * 1100.0 * t_pip) * env_pip * 0.55
        pip2 = np.sin(2.0 * math.pi * 1350.0 * t_pip) * env_pip * 0.55
        wave = np.concatenate((pip1, np.zeros(n_gap, dtype=np.float64), pip2)) * 32767.0
    elif style == "desc_sweep":
        dur_s = 0.11
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        freq_sweep = 1350.0 + (920.0 - 1350.0) * (t / dur_s)
        phase = 2.0 * math.pi * np.cumsum(freq_sweep) / SAMPLE_RATE
        wave = np.sin(phase) * np.hanning(n) * 0.55 * 32767.0
    elif style == "triple_pip":
        n_pip = int(SAMPLE_RATE * 0.030)
        n_gap = int(SAMPLE_RATE * 0.025)
        env = np.hanning(n_pip)
        t = np.arange(n_pip, dtype=np.float64) / SAMPLE_RATE
        gap = np.zeros(n_gap, dtype=np.float64)
        p1 = np.sin(2.0 * math.pi * 1100.0 * t) * env * 0.52
        p2 = np.sin(2.0 * math.pi * 1250.0 * t) * env * 0.52
        p3 = np.sin(2.0 * math.pi * 1400.0 * t) * env * 0.52
        wave = np.concatenate((p1, gap, p2, gap, p3)) * 32767.0
    elif style == "chirp_up":
        dur_s = 0.075
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        freq_sweep = 850.0 + (1650.0 - 850.0) * ((t / dur_s) ** 1.4)
        phase = 2.0 * math.pi * np.cumsum(freq_sweep) / SAMPLE_RATE
        wave = np.sin(phase) * np.hanning(n) * 0.55 * 32767.0
    elif style == "echo_tail":
        n_pip = int(SAMPLE_RATE * 0.065)
        n_gap = int(SAMPLE_RATE * 0.110)
        t = np.arange(n_pip, dtype=np.float64) / SAMPLE_RATE
        base = np.sin(2.0 * math.pi * 1180.0 * t) * np.hanning(n_pip) * 0.55
        tail = base * 0.35
        wave = np.concatenate((base, np.zeros(n_gap, dtype=np.float64), tail)) * 32767.0
    elif style == "warble":
        dur_s = 0.12
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        inst_f = 1150.0 + 180.0 * np.sin(2.0 * math.pi * 28.0 * t)
        phase = 2.0 * math.pi * np.cumsum(inst_f) / SAMPLE_RATE
        wave = np.sin(phase) * np.hanning(n) * 0.55 * 32767.0
    else:
        dur_s = 0.11
        n = int(SAMPLE_RATE * dur_s)
        t = np.arange(n, dtype=np.float64) / SAMPLE_RATE
        freq_sweep = 980.0 + (1240.0 - 980.0) * (t / dur_s)
        phase = 2.0 * math.pi * np.cumsum(freq_sweep) / SAMPLE_RATE
        wave = np.sin(phase) * np.hanning(n) * 0.55 * 32767.0
    return np.clip(wave, -32768, 32767).astype(np.int16)


# ---------------------------------------------------------------------------
# CAT : accès série partagé, verrouillé, avec reconnexion automatique
# ---------------------------------------------------------------------------
class CatController:
    RECONNECT_DELAY_S = 3.0

    def __init__(self, port: str, baud: int):
        self.port = port
        self.baud = baud
        self.ser: serial.Serial | None = None
        self.pc_prefix = "2"
        self._lock = threading.Lock()
        self._last_attempt = 0.0

    @property
    def connected(self) -> bool:
        return bool(self.ser and self.ser.is_open)

    def _close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    def _open(self) -> tuple[bool, str]:
        self._last_attempt = time.monotonic()
        try:
            self.ser = serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=0.5)
            log.info("CAT connecté sur %s (%s bps)", self.port, self.baud)
            return True, f"Connecté à {self.port} ({self.baud} bps)"
        except Exception as e:
            self.ser = None
            return False, f"Erreur {self.port} : {e}"

    def connect(self, port: str, baud: int) -> tuple[bool, str]:
        with self._lock:
            self._close()
            self.port, self.baud = port, int(baud)
            return self._open()

    def close(self):
        with self._lock:
            self._close()

    def _xfer(self, cmd: str) -> str:
        with self._lock:
            if not self.connected:
                if time.monotonic() - self._last_attempt < self.RECONNECT_DELAY_S:
                    return ""
                ok, _ = self._open()
                if not ok:
                    return ""
            try:
                self.ser.reset_input_buffer()
                self.ser.write(f"{cmd};".encode("ascii"))
                return self.ser.read_until(b";").decode("ascii", errors="ignore").strip(";")
            except Exception as e:
                log.warning("CAT perdu (%s) : %s", self.port, e)
                self._close()
                return ""

    async def cmd(self, cmd: str) -> str:
        return await asyncio.to_thread(self._xfer, cmd)


cat = CatController(DEFAULT_SERIAL_PORT, DEFAULT_BAUD_RATE)

audio_gains = {"rx": 2.5, "tx": 1.0}
protections = {"max_tx_seconds": DEFAULT_MAX_TX_SECONDS, "max_swr": DEFAULT_MAX_SWR}
tx_effects = {
    "echo_enabled": False,
    "echo_profile": "sadelta_std",
    "echo_delay_ms": 160,
    "echo_intensity": 0.42,
    "roger_enabled": False,
    "roger_style": "sweep",
    "roger_pre_gap_ms": 450,
    "roger_post_guard_s": 0.16,
}

ft8_settings = {"engine": "ft8lib", "jt9_path": "", "my_call": "", "my_grid": "", "psk_report": True,
                # émission FT8 : décalage audio (Hz), choix auto du trou, niveau audio (%), essais max, log auto
                "tx_offset": 1500, "tx_offset_auto": True, "tx_level": 30, "max_tries": 4, "auto_log": True,
                "watchdog_min": 6,
                "auto_mode": "strong",
                "auto_stop_min": 0, "auto_stop_qsos": 0}   # arrêt auto du CQ / auto-call (0 = pas de limite)   # auto-call : "strong" = station la plus forte, "far" = la plus lointaine   # chien de garde : minutes sans action avant arrêt (1 à 60)
FT8_TX_START_S = 0.5       # début d'émission dans la tranche (comme WSJT-X)
FT8_LATE_MAX_S = 2.5       # au-delà, on attend notre tranche suivante
FT8_TX_HARD_MAX_S = 13.6   # sécurité : une émission FT8 ne dure jamais plus (12,64 s de signal)
_bg_tasks: set = set()
ft8_tx_state = {"t0": 0.0}


def keep_task(coro):
    """Tâche de fond gardée en mémoire (sinon Python peut la supprimer en cours de route)."""
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t

_settings_lock = threading.Lock()


def load_saved_settings():
    if not SETTINGS_FILE.exists():
        return
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        g = raw.get("gains", {})
        if isinstance(g, dict):
            if "rx" in g:
                audio_gains["rx"] = max(0.5, min(25.0, float(g["rx"])))
            if "tx" in g:
                audio_gains["tx"] = max(0.1, min(4.0, float(g["tx"])))
        p = raw.get("protections", {})
        if isinstance(p, dict):
            if "max_swr" in p:
                protections["max_swr"] = max(1.5, min(6.0, float(p["max_swr"])))
            if "max_tx_seconds" in p:
                protections["max_tx_seconds"] = max(15.0, min(600.0, float(p["max_tx_seconds"])))
        fx = raw.get("effects", {})
        if isinstance(fx, dict):
            if "echo_enabled" in fx:
                tx_effects["echo_enabled"] = bool(fx["echo_enabled"])
            if fx.get("echo_profile") in ECHO_PROFILES:
                tx_effects["echo_profile"] = str(fx["echo_profile"])
            if "echo_delay_ms" in fx:
                tx_effects["echo_delay_ms"] = max(60, min(420, int(fx["echo_delay_ms"])))
            if "echo_intensity" in fx:
                tx_effects["echo_intensity"] = max(0.0, min(0.85, float(fx["echo_intensity"])))
            if "roger_enabled" in fx:
                tx_effects["roger_enabled"] = bool(fx["roger_enabled"])
            if fx.get("roger_style") in ROGER_STYLES:
                tx_effects["roger_style"] = str(fx["roger_style"])
            if "roger_pre_gap_ms" in fx:
                tx_effects["roger_pre_gap_ms"] = max(0, min(2000, int(fx["roger_pre_gap_ms"])))
        tb = load_tx_bands(raw.get("tx_bands"))
        if tb:
            TX_BANDS[:] = tb
            log.info("Bandes d'émission lues dans settings.json (%d bandes)", len(tb))
        rc = raw.get("remote", {})
        if isinstance(rc, dict):
            remote_cfg["enabled"] = bool(rc.get("enabled", False))
            if isinstance(rc.get("salt"), str) and isinstance(rc.get("hash"), str):
                remote_cfg["salt"], remote_cfg["hash"] = rc["salt"], rc["hash"]
        f8 = raw.get("ft8", {})
        if isinstance(f8, dict):
            if f8.get("engine") in ("ft8lib", "jt9"):
                ft8_settings["engine"] = f8["engine"]
            for k in ("jt9_path", "my_call", "my_grid"):
                if isinstance(f8.get(k), str):
                    ft8_settings[k] = f8[k].strip()
            if "psk_report" in f8:
                ft8_settings["psk_report"] = bool(f8["psk_report"])
            for k in ("tx_offset_auto", "auto_log"):
                if k in f8:
                    ft8_settings[k] = bool(f8[k])
            if "tx_offset" in f8:
                ft8_settings["tx_offset"] = max(200, min(2900, int(f8["tx_offset"])))
            if "tx_level" in f8:
                ft8_settings["tx_level"] = max(1, min(100, int(f8["tx_level"])))
            if "max_tries" in f8:
                ft8_settings["max_tries"] = max(1, min(15, int(f8["max_tries"])))
            if "watchdog_min" in f8:
                ft8_settings["watchdog_min"] = max(1, min(60, int(f8["watchdog_min"])))
            if f8.get("auto_mode") in ("strong", "far"):
                ft8_settings["auto_mode"] = f8["auto_mode"]
            if "auto_stop_min" in f8:
                ft8_settings["auto_stop_min"] = max(0, min(600, int(f8["auto_stop_min"])))
            if "auto_stop_qsos" in f8:
                ft8_settings["auto_stop_qsos"] = max(0, min(500, int(f8["auto_stop_qsos"])))
        log.info("Réglages chargés depuis %s", SETTINGS_FILE.name)
    except Exception as e:
        log.warning("Impossible de charger %s : %s", SETTINGS_FILE.name, e)


def save_settings():
    payload = {
        "gains": dict(audio_gains),
        "protections": dict(protections),
        "effects": {
            "echo_enabled": tx_effects["echo_enabled"],
            "echo_profile": tx_effects["echo_profile"],
            "echo_delay_ms": tx_effects["echo_delay_ms"],
            "echo_intensity": tx_effects["echo_intensity"],
            "roger_enabled": tx_effects["roger_enabled"],
            "roger_style": tx_effects["roger_style"],
            "roger_pre_gap_ms": tx_effects["roger_pre_gap_ms"],
        },
        "ft8": dict(ft8_settings),
        "remote": dict(remote_cfg),          # mot de passe stocké haché (PBKDF2), jamais en clair
    }
    try:
        with _settings_lock:
            SETTINGS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning("Impossible de sauvegarder %s : %s", SETTINGS_FILE.name, e)


def reset_to_defaults():
    audio_gains["rx"] = 2.5
    audio_gains["tx"] = 1.0
    protections["max_swr"] = DEFAULT_MAX_SWR
    protections["max_tx_seconds"] = DEFAULT_MAX_TX_SECONDS
    tx_effects["echo_enabled"] = False
    tx_effects["echo_profile"] = "sadelta_std"
    tx_effects["echo_delay_ms"] = 160
    tx_effects["echo_intensity"] = 0.42
    tx_effects["roger_enabled"] = False
    tx_effects["roger_style"] = "sweep"
    tx_effects["roger_pre_gap_ms"] = 450
    tx_effects["roger_post_guard_s"] = 0.16
    tx_out.reset_echo()
    save_settings()


load_saved_settings()

radio = {
    "freq": None, "mode": "?", "power": POWER_MIN_W, "squelch": 0, "sql_open": True,
    "smeter": 0, "swr_raw": 0, "mic_gain": 50, "tuner_state": 0,
    "tune_swr_raw": 0, "tune_t0": 0.0,      # TOS lu pendant le cycle TUNE (dernière valeur = TOS après accord)
    "saved_af": "080", "tuner_p1": "1", "antenna": "",
}


def tuner_p1() -> str:
    return radio["tuner_p1"] if TUNER_P1 == "auto" else TUNER_P1
status_msg = {"text": "", "until": 0.0}

# Accès depuis Internet / Tailscale : désactivé par défaut, mot de passe obligatoire, écoute seule
remote_cfg = {"enabled": False, "salt": "", "hash": ""}
REMOTE_SESSION_DAYS = 30
remote_sessions: dict[str, float] = {}          # cookie -> expiration (time.time())
login_fail: dict[str, list] = {}                # ip -> [nombre d'échecs, fin du blocage]


def _pw_hash(password: str, salt: str) -> str:
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()


def remote_password_ok(password: str) -> bool:
    if not remote_cfg["hash"] or not remote_cfg["salt"]:
        return False
    return secrets.compare_digest(_pw_hash(password, remote_cfg["salt"]), remote_cfg["hash"])


ft8_clock = Clock()
ft8 = Ft8Receiver(ft8_clock, ft8_settings)
ft8_op = Ft8Operator(ft8_settings, ft8_clock, ft8, BASE_DIR / "ft8_log.adi")
ft8.on_decoded = ft8_op.on_decodes
ft8.capture = capture_hub
rx_device = {"id": DEFAULT_RX_DEVICE}


def set_message(text: str, seconds: float = 10.0):
    status_msg["text"], status_msg["until"] = text, time.monotonic() + seconds
    if text:
        log.info(text)


def current_message() -> str:
    return status_msg["text"] if time.monotonic() < status_msg["until"] else ""


# ---------------------------------------------------------------------------
# Tampon audio thread-safe (absorbe la dérive d'horloge entre cartes son / WebRTC)
# ---------------------------------------------------------------------------
class JitterBuffer:
    def __init__(self, target_ms: int = 60, max_ms: int = 200):
        self.target = SAMPLE_RATE * target_ms // 1000
        self.max = SAMPLE_RATE * max_ms // 1000
        self._buf = np.zeros(0, dtype=np.int16)
        self._primed = False
        self._lock = threading.Lock()

    def write(self, samples: np.ndarray):
        with self._lock:
            self._buf = np.concatenate((self._buf, samples))
            if len(self._buf) > self.max:
                self._buf = self._buf[-self.target:]
            if len(self._buf) >= self.target:
                self._primed = True

    def read(self, n: int) -> np.ndarray:
        with self._lock:
            if not self._primed or len(self._buf) < n:
                self._primed = False
                return np.zeros(n, dtype=np.int16)
            out, self._buf = self._buf[:n], self._buf[n:]
            return out

    def clear(self):
        with self._lock:
            self._buf = np.zeros(0, dtype=np.int16)
            self._primed = False


def _out_channels(device_index: int) -> int:
    return 2 if sd.query_devices(device_index)["max_output_channels"] >= 2 else 1


def open_playback(device_index: int, source, latency: str | None = None) -> sd.OutputStream:
    """Sortie son pilotée par callback ; `source(n)` renvoie n échantillons int16 mono."""
    channels = _out_channels(device_index)
    lat = latency or AUDIO_LATENCY

    def callback(outdata, frames, time_info, status):
        mono = source(frames)
        outdata[:] = np.repeat(mono[:, None], channels, axis=1)

    stream = sd.OutputStream(
        device=device_index, samplerate=SAMPLE_RATE, channels=channels, dtype="int16",
        blocksize=SAMPLES_PER_FRAME, latency=lat, callback=callback,
    )
    stream.start()
    return stream


def apply_gain(samples_f: np.ndarray, gain: float) -> np.ndarray:
    return np.clip(samples_f * gain, -32768, 32767).astype(np.int16)


# --- MODES SSTV SUPPORTÉS (RX & TX) ---
SSTV_MODES = {
    44: {"name": "Martin M1",  "w": 320, "h": 256, "line_ms": 446.446, "type": "martin",  "scan_ms": 146.432, "sync_ms": 4.862, "sep_ms": 0.572},
    40: {"name": "Martin M2",  "w": 320, "h": 256, "line_ms": 226.798, "type": "martin",  "scan_ms": 73.216,  "sync_ms": 4.862, "sep_ms": 0.572},
    60: {"name": "Scottie S1", "w": 320, "h": 256, "line_ms": 428.220, "type": "scottie", "scan_ms": 138.240, "sync_ms": 9.000, "sep_ms": 1.500},
    56: {"name": "Scottie S2", "w": 320, "h": 256, "line_ms": 277.692, "type": "scottie", "scan_ms": 88.064,  "sync_ms": 9.000, "sep_ms": 1.500},
    8:  {"name": "Robot 36",   "w": 320, "h": 240, "line_ms": 150.000, "type": "robot36", "scan_ms": 88.000,  "sync_ms": 9.000, "sep_ms": 4.500},
    93: {"name": "PD 120",     "w": 640, "h": 496, "line_ms": 508.480, "type": "pd120",   "scan_ms": 121.600, "sync_ms": 20.000,"sep_ms": 2.080},
}

# --- ENCODEUR SSTV TEMPS RÉEL ---
class SSTVEncoder:
    def __init__(self, sample_rate=48000):
        self.fs = sample_rate
        self.phase = 0.0
        self.tx_active = False
        self.tx_progress = 0
        self.tx_status = ""

    def _tone(self, freq_hz: float, dur_ms: float) -> np.ndarray:
        n = max(1, int(round((dur_ms / 1000.0) * self.fs)))
        dphi = 2.0 * math.pi * freq_hz / self.fs
        phases = self.phase + dphi * np.arange(1, n + 1, dtype=np.float64)
        self.phase = float(phases[-1] % (2.0 * math.pi))
        return np.sin(phases).astype(np.float32)

    def _scan_pixels(self, values_u8: np.ndarray, dur_ms: float) -> np.ndarray:
        n = max(1, int(round((dur_ms / 1000.0) * self.fs)))
        freqs = 1500.0 + (values_u8.astype(np.float64) / 255.0) * 800.0
        if len(freqs) != n:
            idx = np.linspace(0, len(freqs) - 1, n)
            freqs = np.interp(idx, np.arange(len(freqs)), freqs)
        dphi = 2.0 * math.pi * freqs / self.fs
        phases = self.phase + np.cumsum(dphi)
        self.phase = float(phases[-1] % (2.0 * math.pi))
        return np.sin(phases).astype(np.float32)

    def _build_vis_header(self, vis_code: int) -> np.ndarray:
        chunks = [
            self._tone(1900.0, 300.0),
            self._tone(1200.0, 10.0),
            self._tone(1900.0, 300.0),
            self._tone(1200.0, 30.0),
        ]
        parity = 0
        for bit_i in range(7):
            bit = (vis_code >> bit_i) & 1
            parity ^= bit
            chunks.append(self._tone(1100.0 if bit else 1300.0, 30.0))
        chunks.append(self._tone(1100.0 if parity else 1300.0, 30.0))
        chunks.append(self._tone(1200.0, 30.0))
        return np.concatenate(chunks)

    def encode_image(self, rgb_bytes: bytes, w: int, h: int, mode_code: int) -> np.ndarray:
        self.phase = 0.0
        spec = SSTV_MODES[mode_code]
        mtype = spec["type"]
        scan = spec["scan_ms"]
        sep = spec["sep_ms"]
        img = np.frombuffer(rgb_bytes, dtype=np.uint8).reshape((h, w, 3))

        audio_parts = [self._build_vis_header(mode_code)]

        if mtype == "martin":
            for y in range(h):
                r, g, b = img[y, :, 0], img[y, :, 1], img[y, :, 2]
                audio_parts.append(self._tone(1200.0, spec["sync_ms"]))
                audio_parts.append(self._tone(1500.0, sep))
                audio_parts.append(self._scan_pixels(g, scan))
                audio_parts.append(self._tone(1500.0, sep))
                audio_parts.append(self._scan_pixels(b, scan))
                audio_parts.append(self._tone(1500.0, sep))
                audio_parts.append(self._scan_pixels(r, scan))
                audio_parts.append(self._tone(1500.0, sep))

        elif mtype == "scottie":
            audio_parts.append(self._tone(1200.0, spec["sync_ms"]))
            for y in range(h):
                r, g, b = img[y, :, 0], img[y, :, 1], img[y, :, 2]
                audio_parts.append(self._tone(1500.0, sep))
                audio_parts.append(self._scan_pixels(g, scan))
                audio_parts.append(self._tone(1500.0, sep))
                audio_parts.append(self._scan_pixels(b, scan))
                audio_parts.append(self._tone(1200.0, spec["sync_ms"]))
                audio_parts.append(self._tone(1500.0, sep))
                audio_parts.append(self._scan_pixels(r, scan))

        elif mtype == "robot36":
            for y in range(h):
                r = img[y, :, 0].astype(np.float32)
                g = img[y, :, 1].astype(np.float32)
                b = img[y, :, 2].astype(np.float32)
                lum = np.clip(16.0 + (65.738 * r + 129.057 * g + 25.064 * b) / 256.0, 0, 255).astype(np.uint8)
                audio_parts.append(self._tone(1200.0, 9.0))
                audio_parts.append(self._tone(1500.0, 3.0))
                audio_parts.append(self._scan_pixels(lum, 88.0))
                if y % 2 == 0:
                    v = np.clip(128.0 + (112.439 * r - 94.154 * g - 18.285 * b) / 256.0, 0, 255).astype(np.uint8)
                    audio_parts.append(self._tone(1500.0, 4.5))
                    audio_parts.append(self._tone(1900.0, 1.5))
                    audio_parts.append(self._scan_pixels(v, 44.0))
                else:
                    u = np.clip(128.0 + (-37.945 * r - 74.494 * g + 112.439 * b) / 256.0, 0, 255).astype(np.uint8)
                    audio_parts.append(self._tone(2300.0, 4.5))
                    audio_parts.append(self._tone(1900.0, 1.5))
                    audio_parts.append(self._scan_pixels(u, 44.0))

        elif mtype == "pd120":
            for y in range(0, h, 2):
                r0, g0, b0 = img[y, :, 0].astype(np.float32), img[y, :, 1].astype(np.float32), img[y, :, 2].astype(np.float32)
                y_next = min(y + 1, h - 1)
                r1, g1, b1 = img[y_next, :, 0].astype(np.float32), img[y_next, :, 1].astype(np.float32), img[y_next, :, 2].astype(np.float32)

                lum0 = np.clip(16.0 + (65.738 * r0 + 129.057 * g0 + 25.064 * b0) / 256.0, 0, 255).astype(np.uint8)
                lum1 = np.clip(16.0 + (65.738 * r1 + 129.057 * g1 + 25.064 * b1) / 256.0, 0, 255).astype(np.uint8)
                rm, gm, bm = 0.5 * (r0 + r1), 0.5 * (g0 + g1), 0.5 * (b0 + b1)
                v = np.clip(128.0 + (112.439 * rm - 94.154 * gm - 18.285 * bm) / 256.0, 0, 255).astype(np.uint8)
                u = np.clip(128.0 + (-37.945 * rm - 74.494 * gm + 112.439 * bm) / 256.0, 0, 255).astype(np.uint8)

                audio_parts.append(self._tone(1200.0, 20.0))
                audio_parts.append(self._tone(1500.0, 2.08))
                audio_parts.append(self._scan_pixels(lum0, 121.6))
                audio_parts.append(self._scan_pixels(v, 121.6))
                audio_parts.append(self._scan_pixels(u, 121.6))
                audio_parts.append(self._scan_pixels(lum1, 121.6))

        full_wave = np.concatenate(audio_parts)
        return np.clip(full_wave * 0.65 * 32767.0, -32768, 32767).astype(np.int16)


class SSTVDecoder:
    def __init__(self, sample_rate=48000):
        self.fs = sample_rate
        self.enabled = False
        self.auto_vis = True
        self.mode_code = 44
        self.current_tone = 0.0
        self.status_text = "En attente"
        self.state = "IDLE"
        self.freq_buf = np.zeros(0, dtype=np.float32)
        self.vis_counter = 0
        self.line_idx = 0
        self.pending_lines = []
        self.clear_event = False
        self.prev_u = None
        self.prev_v = None

        taps = 63
        n = np.arange(taps) - (taps - 1) / 2.0
        fc_low = 1000.0 / sample_rate
        fc_high = 2500.0 / sample_rate
        h = 2 * fc_high * np.sinc(2 * fc_high * n) - 2 * fc_low * np.sinc(2 * fc_low * n)
        h *= np.hamming(taps)
        self.bpf = h / np.sum(h)
        self.filter_tail = np.zeros(taps - 1, dtype=np.float32)

    def reset_image(self, new_mode=None):
        if new_mode is not None and new_mode in SSTV_MODES:
            self.mode_code = new_mode
        self.line_idx = 0
        self.freq_buf = np.zeros(0, dtype=np.float32)
        self.pending_lines.clear()
        self.prev_u = None
        self.prev_v = None
        self.clear_event = True
        if self.enabled:
            self.state = "SYNC_SEARCH" if not self.auto_vis else "VIS_SEARCH"
            self.status_text = f"Réception ({SSTV_MODES[self.mode_code]['name']})"

    def set_enabled(self, flag: bool):
        self.enabled = flag
        if flag:
            self.reset_image()
            self.status_text = "Écoute tonalité VIS (1900 Hz)..."
        else:
            self.state = "IDLE"
            self.status_text = "Décodeur arrêté"

    def set_mode_manual(self, code: int):
        if code == 0:
            self.auto_vis = True
            self.reset_image()
            self.status_text = "Détection auto VIS active"
        elif code in SSTV_MODES:
            self.auto_vis = False
            self.reset_image(code)
            self.state = "DECODING"
            self.status_text = f"Mode forcé : {SSTV_MODES[code]['name']}"

    def _demodulate_fm(self, samples: np.ndarray) -> np.ndarray:
        padded = np.concatenate((self.filter_tail, samples))
        self.filter_tail = padded[-(len(self.bpf) - 1):]
        filtered = np.convolve(padded, self.bpf, mode="valid")

        s0 = filtered[:-1]
        s1 = filtered[1:]
        crossings = np.where((s0 <= 0) & (s1 > 0))[0]
        freqs = np.full(len(filtered), self.current_tone, dtype=np.float32)

        if len(crossings) >= 2:
            exact_pos = crossings + (-s0[crossings] / (s1[crossings] - s0[crossings] + 1e-9))
            periods = np.diff(exact_pos)
            inst_freqs = np.clip(self.fs / (periods + 1e-9), 900.0, 2600.0)
            for i in range(len(inst_freqs)):
                start_i = int(exact_pos[i])
                end_i = int(exact_pos[i + 1])
                freqs[start_i:end_i] = inst_freqs[i]
            freqs[:int(exact_pos[0])] = inst_freqs[0]
            freqs[int(exact_pos[-1]):] = inst_freqs[-1]
            self.current_tone = float(inst_freqs[-1])
        return freqs

    def _freq_to_lum(self, f_arr: np.ndarray) -> np.ndarray:
        val = np.clip((f_arr - 1500.0) / 800.0 * 255.0, 0, 255)
        return val.astype(np.uint8)

    def _sample_channel(self, line_freqs: np.ndarray, start_ms: float, dur_ms: float, width: int) -> np.ndarray:
        s_idx = int((start_ms / 1000.0) * self.fs)
        e_idx = int(((start_ms + dur_ms) / 1000.0) * self.fs)
        seg = line_freqs[max(0, s_idx):min(len(line_freqs), e_idx)]
        if len(seg) < 4:
            return np.zeros(width, dtype=np.uint8)
        indices = np.linspace(0, len(seg) - 1, width).astype(np.int32)
        return self._freq_to_lum(seg[indices])

    def _decode_one_line(self, line_freqs: np.ndarray):
        spec = SSTV_MODES[self.mode_code]
        w, h = spec["w"], spec["h"]
        mtype = spec["type"]
        scan = spec["scan_ms"]
        sep = spec["sep_ms"]

        if mtype == "martin":
            t_g = spec["sync_ms"] + sep
            t_b = t_g + scan + sep
            t_r = t_b + scan + sep
            g = self._sample_channel(line_freqs, t_g, scan, w)
            b = self._sample_channel(line_freqs, t_b, scan, w)
            r = self._sample_channel(line_freqs, t_r, scan, w)
            rgb = np.stack((r, g, b), axis=-1)
            self._push_line(self.line_idx, w, h, rgb)
            self.line_idx += 1

        elif mtype == "scottie":
            t_g = sep
            t_b = t_g + scan + sep
            t_r = t_b + scan + spec["sync_ms"] + sep
            g = self._sample_channel(line_freqs, t_g, scan, w)
            b = self._sample_channel(line_freqs, t_b, scan, w)
            r = self._sample_channel(line_freqs, t_r, scan, w)
            rgb = np.stack((r, g, b), axis=-1)
            self._push_line(self.line_idx, w, h, rgb)
            self.line_idx += 1

        elif mtype == "robot36":
            y = self._sample_channel(line_freqs, 12.0, 88.0, w).astype(np.float32)
            c = self._sample_channel(line_freqs, 106.0, 44.0, w).astype(np.float32)
            if self.line_idx % 2 == 0:
                self.prev_v = c
                u = self.prev_u if self.prev_u is not None else np.full(w, 128.0)
                v = c
            else:
                self.prev_u = c
                u = c
                v = self.prev_v if self.prev_v is not None else np.full(w, 128.0)
            r = np.clip(1.164 * (y - 16.0) + 1.596 * (v - 128.0), 0, 255).astype(np.uint8)
            g = np.clip(1.164 * (y - 16.0) - 0.392 * (u - 128.0) - 0.813 * (v - 128.0), 0, 255).astype(np.uint8)
            b = np.clip(1.164 * (y - 16.0) + 2.017 * (u - 128.0), 0, 255).astype(np.uint8)
            rgb = np.stack((r, g, b), axis=-1)
            self._push_line(self.line_idx, w, h, rgb)
            self.line_idx += 1

        elif mtype == "pd120":
            y0 = self._sample_channel(line_freqs, 22.08, 121.6, w).astype(np.float32)
            v = self._sample_channel(line_freqs, 143.68, 121.6, w).astype(np.float32)
            u = self._sample_channel(line_freqs, 265.28, 121.6, w).astype(np.float32)
            y1 = self._sample_channel(line_freqs, 386.88, 121.6, w).astype(np.float32)
            for y_plane in (y0, y1):
                if self.line_idx < h:
                    r = np.clip(1.164 * (y_plane - 16.0) + 1.596 * (v - 128.0), 0, 255).astype(np.uint8)
                    g = np.clip(1.164 * (y_plane - 16.0) - 0.392 * (u - 128.0) - 0.813 * (v - 128.0), 0, 255).astype(np.uint8)
                    b = np.clip(1.164 * (y_plane - 16.0) + 2.017 * (u - 128.0), 0, 255).astype(np.uint8)
                    rgb = np.stack((r, g, b), axis=-1)
                    self._push_line(self.line_idx, w, h, rgb)
                    self.line_idx += 1

        if self.line_idx >= h:
            self.status_text = f"Image terminée ({spec['name']})"
            self.state = "VIS_SEARCH" if self.auto_vis else "SYNC_SEARCH"
            self.line_idx = 0

    def _push_line(self, y: int, w: int, h: int, rgb: np.ndarray):
        b64 = base64.b64encode(rgb.tobytes()).decode("ascii")
        self.pending_lines.append({"y": y, "w": w, "h": h, "rgb": b64})
        if len(self.pending_lines) > 256:
            self.pending_lines.pop(0)

    def _search_vis(self):
        fs = self.fs
        blk = int(0.010 * fs)
        need_after = int(0.300 * fs)
        pos = 0
        while pos + blk <= len(self.freq_buf):
            avg_f = float(np.mean(self.freq_buf[pos:pos + blk]))
            if 1840 <= avg_f <= 1960:
                self.vis_counter += 1
                pos += blk
                continue
            if self.vis_counter >= 18 and avg_f < 1600:
                seg = self.freq_buf[pos:pos + blk]
                onset = pos + int(np.argmax(seg < 1600))
                if onset + need_after > len(self.freq_buf):
                    break
                start_bit = float(np.mean(self.freq_buf[onset + int(0.004 * fs):onset + int(0.026 * fs)]))
                if 1130 <= start_bit <= 1270:
                    code = 0
                    for bit_i in range(7):
                        b0 = onset + int((0.030 + bit_i * 0.030 + 0.006) * fs)
                        b1 = onset + int((0.030 + bit_i * 0.030 + 0.024) * fs)
                        if float(np.mean(self.freq_buf[b0:b1])) < 1200.0:
                            code |= (1 << bit_i)
                    skip = onset + need_after
                    if code in SSTV_MODES and SSTV_MODES[code]["type"] == "scottie":
                        skip += int(SSTV_MODES[code]["sync_ms"] / 1000.0 * fs)
                    self.freq_buf = self.freq_buf[skip:]
                    self.vis_counter = 0
                    if code in SSTV_MODES:
                        self.mode_code = code
                        self.line_idx = 0
                        self.prev_u = self.prev_v = None
                        self.clear_event = True
                        self.state = "DECODING"
                        self.status_text = f"VIS détecté : {SSTV_MODES[code]['name']}"
                    return
                pos = onset + int(0.010 * fs)
                continue
            if avg_f < 1800 or avg_f > 2000:
                self.vis_counter = 0
            pos += blk
        self.freq_buf = self.freq_buf[pos:]
        if len(self.freq_buf) > 2 * fs:
            self.freq_buf = self.freq_buf[-fs:]

    def process_audio(self, mono_f: np.ndarray):
        if not self.enabled:
            return
        freqs = self._demodulate_fm(mono_f)
        self.freq_buf = np.concatenate((self.freq_buf, freqs))

        if self.state == "VIS_SEARCH":
            self._search_vis()

        if self.state == "SYNC_SEARCH":
            sync_samples = int(0.0045 * self.fs)
            while len(self.freq_buf) >= sync_samples:
                if float(np.mean(self.freq_buf[:sync_samples])) < 1280.0:
                    self.state = "DECODING"
                    self.line_idx = 0
                    self.status_text = f"Décodage {SSTV_MODES[self.mode_code]['name']}..."
                    break
                self.freq_buf = self.freq_buf[sync_samples:]

        if self.state == "DECODING":
            spec = SSTV_MODES[self.mode_code]
            line_samples = int((spec["line_ms"] / 1000.0) * self.fs)
            search_win = int(0.004 * self.fs)
            sync_off = 0
            if spec["type"] == "scottie":
                sync_off = int(((2 * spec["sep_ms"]) + (2 * spec["scan_ms"])) / 1000.0 * self.fs)
            probe = line_samples + sync_off
            lines_per_window = 2 if spec["type"] == "pd120" else 1
            while self.state == "DECODING":
                last_line = self.line_idx + lines_per_window >= spec["h"]
                need = line_samples if last_line else probe + search_win
                if len(self.freq_buf) < need:
                    break
                line_data = self.freq_buf[:line_samples]
                offset = 0
                if not last_line:
                    head = self.freq_buf[probe - search_win:probe + search_win]
                    sync_pos = np.where(head < 1280.0)[0]
                    if len(sync_pos) > 0:
                        offset = int(sync_pos[0]) - search_win
                self.freq_buf = self.freq_buf[line_samples + offset:]

                self._decode_one_line(line_data)
                if self.state == "DECODING":
                    self.status_text = f"{spec['name']} — Ligne {self.line_idx}/{spec['h']}"


# ---------------------------------------------------------------------------
# SSTV : décodage dans un thread séparé (ne ralentit jamais l'audio)
# ---------------------------------------------------------------------------
class SstvReceiver:
    def __init__(self):
        self.dec = SSTVDecoder(SAMPLE_RATE)
        self.lock = threading.Lock()
        self.q: queue.Queue = queue.Queue(maxsize=250)
        threading.Thread(target=self._run, daemon=True, name="sstv-rx").start()

    def feed(self, mono_f: np.ndarray):
        if self.dec.enabled:
            try:
                self.q.put_nowait(mono_f.copy())
            except queue.Full:
                pass

    def _run(self):
        while True:
            chunk = self.q.get()
            with self.lock:
                try:
                    self.dec.process_audio(chunk)
                except Exception as e:
                    log.warning("Décodeur SSTV : %s", e)

    def set_enabled(self, flag: bool):
        with self.lock:
            self.dec.set_enabled(flag)

    def set_mode(self, code: int):
        with self.lock:
            self.dec.set_mode_manual(code)

    def clear(self):
        with self.lock:
            self.dec.reset_image()

    def snapshot(self, drain: bool = True) -> dict:
        with self.lock:
            if drain:
                lines, self.dec.pending_lines = self.dec.pending_lines, []
                clear, self.dec.clear_event = self.dec.clear_event, False
            else:
                lines, clear = [], False
            return {
                "enabled": self.dec.enabled,
                "tone": round(self.dec.current_tone),
                "status": self.dec.status_text,
                "mode_name": SSTV_MODES[self.dec.mode_code]["name"],
                "clear": clear,
                "lines": lines,
            }


sstv_rx = SstvReceiver()
sstv_encoder = SSTVEncoder(SAMPLE_RATE)
sstv_tx = {"active": False, "progress": 0, "status": "", "task": None}


# ---------------------------------------------------------------------------
# ASC (squelch automatique façon President) : ouvre sur la voix, pas sur le souffle
# ---------------------------------------------------------------------------
class AutoSquelch:
    """Squelch automatique : s'ouvre sur la voix, reste fermé sur le souffle.
    Fonctionne sur l'audio déjà filtré par le poste (300-3000 Hz) :
    - planéité spectrale dans la bande voix (souffle = spectre plat, voix = harmoniques)
    - niveau par rapport au bruit de fond mesuré en continu"""
    FS = SAMPLE_RATE
    def __init__(self, sensitivity: float = 1.0):
        self.enabled = False
        self.open = False
        self.sensitivity = sensitivity
        self._hold = 0
        self._floor = None
        self._win = None

    def evaluate(self, mono_f: np.ndarray) -> bool:
        n = len(mono_f)
        if self._win is None or len(self._win) != n:
            self._win = np.hanning(n).astype(np.float32)
        x = (mono_f - float(np.mean(mono_f))) * self._win
        power = np.abs(np.fft.rfft(x)) ** 2
        hz = self.FS / n
        band = power[int(300 / hz):int(2700 / hz)] + 1e-6
        energy = float(np.mean(band))
        flatness = float(np.exp(np.mean(np.log(band)))) / energy

        if self._floor is None:
            self._floor = energy
        elif energy < self._floor:
            self._floor = 0.8 * self._floor + 0.2 * energy      # suit vite le bruit qui baisse
        else:
            self._floor *= 1.003                                 # remonte lentement (~15 %/s)
        snr = energy / (self._floor + 1e-6)

        s = self.sensitivity
        voice = (flatness < 0.30 * s and snr > 2.5 / s) or snr > 12.0 / s
        if voice:
            self._hold = 25          # ~500 ms de maintien entre les mots
        elif self._hold > 0:
            self._hold -= 1
        self.open = self._hold > 0
        return self.open


asc = AutoSquelch(ASC_SENSITIVITY)


# ---------------------------------------------------------------------------
# Écoute locale (casque / HP du PC)
# ---------------------------------------------------------------------------
class LocalMonitor:
    def __init__(self):
        self.buffer = JitterBuffer(target_ms=60, max_ms=220)
        self.stream: sd.OutputStream | None = None
        self.device = "none"

    @property
    def active(self) -> bool:
        return self.stream is not None

    def set_device(self, dev_id):
        self.stop()
        if dev_id not in (None, "none", ""):
            self.buffer.clear()
            self.stream = open_playback(int(dev_id), self.buffer.read)
            self.device = str(dev_id)

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.stream = None
        self.device = "none"


monitor = LocalMonitor()


# ---------------------------------------------------------------------------
# Sortie TX unique vers la carte son du poste : micro (+ écho SadeltA / EC-990P) / Roger Beep / SSTV
# ---------------------------------------------------------------------------
class TxOutput:
    def __init__(self):
        self.device: int | None = None
        self.stream: sd.OutputStream | None = None
        self.mic = JitterBuffer(target_ms=100, max_ms=300)
        self._lock = threading.Lock()
        self._sstv: np.ndarray | None = None
        self._sstv_pos = 0
        self._beep: np.ndarray | None = None
        self._beep_pos = 0
        self._max_delay = int(0.450 * SAMPLE_RATE)
        self._echo_buf = np.zeros(self._max_delay, dtype=np.float32)

    def ensure(self, device: int):
        if self.stream is not None and self.device == device:
            return
        self.close()
        self.stream = open_playback(device, self._source)
        self.device = device

    def close(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.stream = None

    def reset_echo(self):
        with self._lock:
            self._echo_buf.fill(0.0)

    def _apply_echo_processor(self, mono_f: np.ndarray) -> np.ndarray:
        if not tx_effects["echo_enabled"]:
            self._echo_buf.fill(0.0)
            return mono_f
        n = len(mono_f)
        profile = tx_effects.get("echo_profile", "sadelta_std")
        delay_ms = int(tx_effects["echo_delay_ms"])
        decay = float(tx_effects["echo_intensity"])

        if profile == "sadelta_plus":
            d1 = max(480, min(self._max_delay - n, int((delay_ms / 1000.0) * SAMPLE_RATE)))
            d2 = max(480, min(self._max_delay - n, int(((delay_ms * 1.65) / 1000.0) * SAMPLE_RATE)))
            tap1 = self._echo_buf[self._max_delay - d1:self._max_delay - d1 + n]
            tap2 = self._echo_buf[self._max_delay - d2:self._max_delay - d2 + n]
            boosted = np.tanh((mono_f / 32768.0) * 1.28) * 32768.0
            mixed = boosted + tap1 * decay + tap2 * (decay * 0.42)
            fb = boosted + tap1 * (decay * 0.65)
        elif profile == "ec990p":
            d1 = max(480, min(self._max_delay - n, int((delay_ms / 1000.0) * SAMPLE_RATE)))
            d2 = max(480, min(self._max_delay - n, int(((delay_ms * 1.85) / 1000.0) * SAMPLE_RATE)))
            tap1 = self._echo_buf[self._max_delay - d1:self._max_delay - d1 + n]
            tap2 = self._echo_buf[self._max_delay - d2:self._max_delay - d2 + n]
            raw_echo = tap1 * (decay * 1.12) + tap2 * (decay * 0.55)
            kernel = np.array([0.25, 0.5, 0.25], dtype=np.float32)
            filtered_echo = np.convolve(raw_echo, kernel, mode="same")
            mixed = mono_f * 1.12 + filtered_echo
            fb = mono_f + filtered_echo * 0.72
        else:
            delay_samples = max(480, min(self._max_delay - n, int((delay_ms / 1000.0) * SAMPLE_RATE)))
            read_start = self._max_delay - delay_samples
            delayed = self._echo_buf[read_start:read_start + n]
            mixed = mono_f + delayed * decay
            fb = mixed

        self._echo_buf = np.roll(self._echo_buf, -n)
        self._echo_buf[-n:] = np.clip(fb, -32768.0, 32767.0)
        return mixed

    def _source(self, n: int) -> np.ndarray:
        with self._lock:
            if self._sstv is not None:
                chunk = self._sstv[self._sstv_pos:self._sstv_pos + n]
                self._sstv_pos += n
                if self._sstv_pos >= len(self._sstv):
                    self._sstv = None
                if len(chunk) < n:
                    chunk = np.concatenate((chunk, np.zeros(n - len(chunk), dtype=np.int16)))
                return chunk

            if self._beep is not None:
                chunk = self._beep[self._beep_pos:self._beep_pos + n]
                self._beep_pos += n
                if self._beep_pos >= len(self._beep):
                    self._beep = None
                if len(chunk) < n:
                    chunk = np.concatenate((chunk, np.zeros(n - len(chunk), dtype=np.int16)))
                return chunk

        if ptt.active and ptt.source == "ptt":
            raw_mic = self.mic.read(n).astype(np.float32)
            with self._lock:
                mixed = self._apply_echo_processor(raw_mic)
            return np.clip(mixed, -32768, 32767).astype(np.int16)

        with self._lock:
            self._echo_buf.fill(0.0)
        return np.zeros(n, dtype=np.int16)

    def play_sstv(self, pcm: np.ndarray):
        with self._lock:
            self._sstv, self._sstv_pos = pcm, 0

    def stop_sstv(self):
        with self._lock:
            self._sstv = None

    def sstv_progress(self) -> tuple[bool, int]:
        with self._lock:
            if self._sstv is None:
                return False, 100
            return True, int(self._sstv_pos * 100 / len(self._sstv))

    def queue_roger_beep(self, style: str):
        beep = build_roger_beep_pcm(style)
        with self._lock:
            self._beep, self._beep_pos = beep, 0
            self._echo_buf.fill(0.0)

    def has_pending_beep(self) -> bool:
        with self._lock:
            return self._beep is not None


tx_out = TxOutput()
tx_device = {"id": DEFAULT_TX_DEVICE}


# ---------------------------------------------------------------------------
# Piste audio RX (Yaesu -> navigateur + écoute locale + décodeur SSTV)
# ---------------------------------------------------------------------------
def _push_latest(q: asyncio.Queue, item):
    if q.full():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(item)


class YaesuRxTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, device_index: int):
        super().__init__()
        self.pts = 0
        self.rx_level = 0.0
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=5)
        self.loop = asyncio.get_running_loop()
        # capture partagée : plusieurs navigateurs + FT8 sur la même entrée (obligatoire sous Linux)
        self.stream = capture_hub.open_input(device_index, self._audio_callback)
        self.stream.start()

    def _audio_callback(self, indata, frames, time_info, status):
        mono_f = indata[:, 0].astype(np.float32)

        if not ptt.active:
            sstv_rx.feed(mono_f)

        gate_open = asc.evaluate(mono_f) if asc.enabled else radio["sql_open"]
        if ptt.active or not gate_open:
            mono = np.zeros(frames, dtype=np.int16)
            self.rx_level = 0.0
        else:
            mono = apply_gain(mono_f, audio_gains["rx"])
            rms = float(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
            self.rx_level = min(100.0, (rms / 32768.0) * 300.0)

        if monitor.active:
            monitor.buffer.write(mono)
        try:
            self.loop.call_soon_threadsafe(_push_latest, self.queue, mono)
        except RuntimeError:
            pass

    async def recv(self):
        data = await self.queue.get()
        frame = AudioFrame.from_ndarray(data.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = SAMPLE_RATE
        frame.pts = self.pts
        frame.time_base = fractions.Fraction(1, SAMPLE_RATE)
        self.pts += data.shape[0]
        return frame

    def stop(self):
        super().stop()
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass


async def receive_mic(track):
    """Micro du navigateur -> tampon TX. Hors émission, les trames sont jetées :
    aucun « vieux son » ne peut s'accumuler (modulation immédiate à l'appui du PTT)."""
    resampler = AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    try:
        while True:
            frame = await track.recv()
            if not (ptt.active and ptt.source == "ptt"):
                continue
            for r_frame in resampler.resample(frame):
                mono_f = r_frame.to_ndarray().flatten().astype(np.float32)
                tx_out.mic.write(apply_gain(mono_f, audio_gains["tx"]))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Émission : PTT micro, SSTV, TUNE — un seul point d'entrée, toutes les vérifications
# ---------------------------------------------------------------------------
class PttManager:
    def __init__(self):
        self.active = False
        self.source = ""             # "ptt" | "sstv"
        self.owner: WebSocket | None = None
        self.started = 0.0
        self.last_keepalive = 0.0
        self.last_reason = ""
        self.cut_count = 0           # incrémenté à chaque coupure forcée
        self._swr_high = 0

    async def start(self, source: str, ws: WebSocket | None = None) -> tuple[bool, str]:
        now = time.monotonic()
        if self.active:
            if source == "ptt" and self.source == "ptt" and self.owner is ws:
                self.last_keepalive = now
                return True, "OK"
            return False, "Émission déjà en cours"

        r = await cat.cmd("FA")
        if r.startswith("FA") and r[2:].isdigit():
            radio["freq"] = int(r[2:])
        max_w = band_max_power(radio["freq"])
        if max_w is None:
            f = radio["freq"]
            return False, f"TX bloqué : {f / 1e6:.3f} MHz hors des bandes autorisées" if f else "TX bloqué : fréquence inconnue"

        if radio["power"] > max_w:
            await cat.cmd(f"PC{cat.pc_prefix}{max_w:03d}")
            radio["power"] = max_w

        tx_out.mic.clear()
        tx_out.reset_echo()
        self.active, self.source, self.owner = True, source, ws
        self.started = self.last_keepalive = now
        self._swr_high = 0
        await cat.cmd("TX1")
        log.info("TX ON (%s) sur %s Hz", source, radio["freq"])
        return True, "OK"

    def keepalive(self, ws: WebSocket):
        if self.active and self.source == "ptt" and self.owner is ws:
            self.last_keepalive = time.monotonic()

    async def release(self, reason: str = "", with_roger: bool = False):
        was_active = self.active
        was_ptt = (self.source == "ptt")
        if self.source in ("sstv", "ft8"):
            tx_out.stop_sstv()
        self.active, self.owner, self.source = False, None, ""
        tx_out.mic.clear()

        if was_active and was_ptt and with_roger and not reason and tx_effects["roger_enabled"]:
            try:
                tx_out.reset_echo()
                pre_gap_s = max(0.0, min(2.0, tx_effects.get("roger_pre_gap_ms", 450) / 1000.0))
                if pre_gap_s > 0:
                    await asyncio.sleep(pre_gap_s)
                await asyncio.to_thread(tx_out.ensure, tx_device["id"])
                tx_out.queue_roger_beep(tx_effects["roger_style"])
                deadline = time.monotonic() + 1.0
                while tx_out.has_pending_beep() and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                post_guard_s = max(0.05, min(0.40, tx_effects.get("roger_post_guard_s", 0.16)))
                await asyncio.sleep(post_guard_s)
            except Exception:
                pass

        await cat.cmd("TX0")
        if was_active:
            log.info("TX OFF %s", f"({reason})" if reason else "")
            if reason:
                self.last_reason = reason
                self.cut_count += 1
                set_message(reason)

    def check_swr(self, raw: int):
        swr_val = raw_to_swr(raw)
        if swr_val is not None and swr_val >= protections["max_swr"]:
            self._swr_high += 1
        else:
            self._swr_high = 0
        return self._swr_high >= SWR_TRIP_COUNT

    async def watchdog(self):
        while True:
            await asyncio.sleep(0.25)
            if not self.active:
                continue
            now = time.monotonic()
            if self.source == "ptt" and now - self.last_keepalive > PTT_KEEPALIVE_TIMEOUT_S:
                await self.release("Sécurité TX : liaison PTT perdue")
            elif now - self.started > protections["max_tx_seconds"]:
                await self.release(f"Sécurité TX : temps max ({int(protections['max_tx_seconds'])} s) atteint")

    def elapsed(self) -> float:
        return round(time.monotonic() - self.started, 1) if self.active else 0.0


ptt = PttManager()
ft8.paused_by_tx = lambda: ptt.active
ft8.dial_freq = lambda: radio["freq"]
ft8_op.dial_freq = lambda: radio["freq"]
ft8_op.power = lambda: radio["power"]


def _worked_info(call: str):
    w = ft8_op.log.worked.get(call)
    if not w:
        return None
    return {"last": w["last"], "last_band": w["last_band"], "this_band": band_of(radio["freq"]) in w["bands"]}


ft8.worked_info = _worked_info


def ft8_set_enabled(flag: bool) -> str:
    """Active/coupe la réception FT8 (flux audio séparé sur la carte son RX du poste)."""
    if flag:
        try:
            ft8.start(rx_device["id"])
        except Exception as e:
            ft8.enabled = False
            return f"FT8 : impossible d'ouvrir la carte son RX {rx_device['id']} : {e}"
        ft8.enabled = True
        ft8.status = "Écoute… premier décodage à la fin de la tranche de 15 s"
        return ""
    ft8.enabled = False
    ft8.stop_stream()
    ft8.status = "Arrêté"
    return ""


ft8_saved = {"squelch": None}


async def ft8_enable(flag: bool):
    """Démarre/arrête la réception FT8 et prépare le poste automatiquement."""
    if flag:
        if ft8_settings.get("engine", "ft8lib") == "ft8lib":
            ft8.status = "Vérification du décodeur ft8lib…"
            ok, msg = await asyncio.to_thread(ensure_ft8lib)
            ft8.engine_msg = ""
            if not ok:
                ft8.status = msg
                set_message(msg, 15)
        # Poste prêt pour le FT8 : squelch ouvert, ASC coupé, mode DATA-U
        if ft8_saved["squelch"] is None:
            ft8_saved["squelch"] = radio["squelch"]
        await set_asc(False)
        if radio["squelch"] != 0:
            await cat.cmd("SQ0000")
            radio["squelch"] = 0
        if radio["mode"] not in ("C", "8", "A", "F") and not ptt.active:
            await cat.cmd("MD0C")
            radio["mode"] = "C"
        msg = await asyncio.to_thread(ft8_set_enabled, True)
        if msg:
            set_message(msg)
    else:
        ft8_op.abandon()
        if ptt.active and ptt.source == "ft8":
            await ptt.release()
        await asyncio.to_thread(ft8_set_enabled, False)
        if ft8_saved["squelch"]:
            await cat.cmd(f"SQ0{ft8_saved['squelch']:03d}")
            radio["squelch"] = ft8_saved["squelch"]
        ft8_saved["squelch"] = None


def ntp_loop():
    while True:
        ft8_clock.sync_ntp()
        time.sleep(600 if ft8_clock.ntp_ok else 120)


# ---------------------------------------------------------------------------
# Émission FT8 : une tranche sur deux, calée sur l'heure UTC corrigée
# ---------------------------------------------------------------------------
async def ft8_tx_loop():
    done_slot = -1.0
    while True:
        await asyncio.sleep(0.05)
        try:
            if ptt.active and ptt.source == "ft8":
                # 2e sécurité, indépendante de la fin de lecture audio
                if time.monotonic() - ft8_tx_state["t0"] > FT8_TX_HARD_MAX_S:
                    log.warning("FT8 : émission coupée par la sécurité de durée")
                    await ptt.release()
                    ft8_op.tx_finished(True)
                continue
            if not ft8.enabled or ptt.active:
                continue
            now = ft8_clock.now()
            slot = math.floor(now / SLOT_S) * SLOT_S
            into = now - slot
            if slot == done_slot or into > FT8_LATE_MAX_S or into < FT8_TX_START_S - 0.4:
                continue
            msg = ft8_op.message_for_slot(slot)
            if not msg:
                continue
            done_slot = slot
            await ft8_transmit(msg, slot)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("FT8 TX : %s", e)


async def ft8_transmit(msg: str, slot: float):
    if ft8_op.last_sent == "" or (ft8_op.role == "cq" and not ft8_op.partner and ft8_op.cq_count == 0):
        ft8_op.choose_offset()
    try:
        audio = await asyncio.to_thread(ft8_op.audio_for, msg, SAMPLE_RATE)
    except ValueError as e:
        ft8_op.tx_failed(str(e))
        set_message(f"FT8 : {e}")
        return
    if radio["mode"] not in ("C", "8", "A", "F"):
        await cat.cmd("MD0C")
        radio["mode"] = "C"
    ok, err = await ptt.start("ft8")
    ft8_tx_state["t0"] = time.monotonic()
    if not ok:
        ft8_op.tx_failed(err)
        set_message(f"FT8 : {err}")
        return
    await asyncio.to_thread(tx_out.ensure, tx_device["id"])
    wait = slot + FT8_TX_START_S - ft8_clock.now()
    if wait > 0:
        await asyncio.sleep(wait)
    skip = max(0.0, ft8_clock.now() - (slot + FT8_TX_START_S))
    level = max(0.01, min(1.0, ft8_settings.get("tx_level", 30) / 100.0))
    pcm = np.clip(audio[int(skip * SAMPLE_RATE):] * level * 32767.0, -32768, 32767).astype(np.int16)
    if not ptt.active or ptt.source != "ft8":
        ft8_op.tx_finished(False)
        return
    tx_out.play_sstv(pcm)
    ft8_op.tx_started(msg, slot)
    keep_task(_ft8_wait_end())


async def _ft8_wait_end():
    completed = False
    t0 = time.monotonic()
    warned = False
    try:
        while True:
            await asyncio.sleep(0.1)
            if not ptt.active or ptt.source != "ft8":
                break
            playing, pct = tx_out.sstv_progress()
            if playing and pct == 0 and not warned and time.monotonic() - t0 > 2.0:
                warned = True
                log.warning("FT8 : la sortie audio TX ne lit pas le signal (périphérique %s)", tx_device["id"])
                ft8_tx_state["silent"] = ft8_tx_state.get("silent", 0) + 1
                await ptt.release()                     # inutile d'émettre une porteuse sans signal
                if ft8_tx_state["silent"] >= 2:
                    ft8_op.tx_failed("la sortie audio TX ne joue pas le signal")
                keep_task(recover_audio("la sortie audio TX ne joue pas le signal", force=True))
                break
            if playing and pct > 0:
                ft8_tx_state["silent"] = 0
            if not playing:
                completed = True
                await asyncio.sleep(0.1)
                break
    finally:
        if ptt.active and ptt.source == "ft8":
            await ptt.release()
        ft8_op.tx_finished(completed)


async def run_sstv_transmission(pcm: np.ndarray, mode_name: str):
    sstv_tx.update(active=True, progress=0, status=f"Émission {mode_name} en cours…")
    try:
        await asyncio.to_thread(tx_out.ensure, tx_device["id"])
        await asyncio.sleep(0.15)
        tx_out.play_sstv(pcm)
        while True:
            await asyncio.sleep(0.25)
            playing, pct = tx_out.sstv_progress()
            sstv_tx["progress"] = pct
            if not ptt.active or ptt.source != "sstv":
                sstv_tx["status"] = "Émission SSTV interrompue."
                break
            if not playing:
                sstv_tx.update(progress=100, status=f"Émission {mode_name} terminée.")
                await asyncio.sleep(0.2)
                break
    except asyncio.CancelledError:
        sstv_tx["status"] = "Émission SSTV interrompue."
    except Exception as e:
        sstv_tx["status"] = f"Erreur SSTV : {e}"
    finally:
        tx_out.stop_sstv()
        if ptt.active and ptt.source == "sstv":
            await ptt.release()
        sstv_tx["active"] = False


# ---------------------------------------------------------------------------
# Lecture périodique du poste + diffusion à tous les navigateurs
# ---------------------------------------------------------------------------
clients: set[WebSocket] = set()
pcs: set[RTCPeerConnection] = set()


def _num(resp: str, prefix: str) -> int | None:
    if resp.startswith(prefix) and resp[len(prefix):].isdigit():
        return int(resp[len(prefix):])
    return None


async def poll_radio_once():
    if ptt.active:
        raw = _num(await cat.cmd("RM6"), "RM6")
        if raw is not None and 0 <= raw <= 255:
            radio["swr_raw"] = raw
            swr_val = raw_to_swr(raw)
            if swr_val is not None and ptt.check_swr(raw):
                await ptt.release(f"Sécurité TX : ROS {swr_val:.1f}:1 ≥ max {protections['max_swr']:.1f}:1")
        else:
            radio["swr_raw"] = 0
        return

    f = _num(await cat.cmd("FA"), "FA")
    radio["freq"] = f
    r = await cat.cmd("MD0")
    radio["mode"] = r[3:] if r.startswith("MD0") else "?"
    r = await cat.cmd("PC")
    if r.startswith("PC") and r[2:].isdigit():
        val = r[2:]
        if len(val) == 4:
            cat.pc_prefix, radio["power"] = val[0], int(val[1:])
        else:
            cat.pc_prefix, radio["power"] = "", int(val)
    if not asc.enabled:
        v = _num(await cat.cmd("SQ0"), "SQ0")
        if v is not None:
            radio["squelch"] = v
    v = _num(await cat.cmd("MG"), "MG")
    if v is not None:
        radio["mic_gain"] = v
    r = await cat.cmd(ANT_SELECT_EX)
    if r.startswith(ANT_SELECT_EX) and r[len(ANT_SELECT_EX):] in ("0", "1"):
        radio["antenna"] = "2" if r[-1] == "1" else "1"
    # Réponse ACp1p2p3 : p3 = 0 OFF, 1 ON, 3 accord en cours
    r = await cat.cmd("AC")
    if r.startswith("AC") and len(r) >= 5 and r[2:5].isdigit():
        radio["tuner_p1"] = r[2]          # type de tuner annoncé par le poste
        p3 = r[4]
        radio["tuner_state"] = 2 if p3 == "3" else (1 if p3 == "1" else 0)
    radio["smeter"] = _num(await cat.cmd("SM0"), "SM0") or 0
    radio["swr_raw"] = 0
    # Cycle TUNE : le poste émet sa porteuse d'accord -> on lit le TOS comme en émission
    if radio["tuner_state"] == 2 or time.monotonic() - radio["tune_t0"] < 3.0:
        raw = _num(await cat.cmd("RM6"), "RM6")
        if raw is not None and 0 < raw <= 255:
            radio["swr_raw"] = raw
            radio["tune_swr_raw"] = raw

    if asc.enabled:
        radio["sql_open"] = asc.open
    elif radio["squelch"] == 0:
        radio["sql_open"] = True
    else:
        r = await cat.cmd("BY")
        if r.startswith("BY") and len(r) >= 4 and r[2:].isdigit():
            radio["sql_open"] = "1" in r[2:]
        else:
            radio["sql_open"] = radio["smeter"] >= int(radio["squelch"] / 100 * 255)


_ft8_sent = {"version": -1}


def build_status(drain: bool = True) -> dict:
    rx_lvl = 0.0
    for pc in pcs:
        track = getattr(pc, "rx_track", None)
        if track is not None:
            rx_lvl = round(track.rx_level, 1)
    max_w = band_max_power(radio["freq"])
    freq = radio["freq"]
    return {
        "com_connected": cat.connected,
        "com_port": cat.port,
        "freq": f"{freq:09d}" if freq is not None else "---",
        "mode": radio["mode"],
        "smeter": radio["smeter"],
        "swr_raw": radio["swr_raw"],
        "tx": ptt.active,
        "tx_source": ptt.source,
        "tx_elapsed": ptt.elapsed(),
        "max_tx_seconds": protections["max_tx_seconds"],
        "max_swr": protections["max_swr"],
        "tx_allowed": max_w is not None,
        "hb3_max_w": max_w or 0,
        "tx_bands": TX_BANDS,
        "tx_error": current_message(),
        "ptt_cut_id": ptt.cut_count,
        "power": radio["power"],
        "power_min": POWER_MIN_W,
        "tuner_state": radio["tuner_state"],
        "tuning": radio["tuner_state"] == 2,
        "remote": {"enabled": remote_cfg["enabled"], "has_password": bool(remote_cfg["hash"]),
                   "sessions": sum(1 for v in remote_sessions.values() if v > time.time())},
        "tune_swr_raw": radio["tune_swr_raw"],
        "antenna": radio["antenna"],
        "squelch": radio["squelch"],
        "mic_gain": radio["mic_gain"],
        "asc_enabled": asc.enabled,
        "sql_open": radio["sql_open"],
        "rx_audio_level": rx_lvl,
        "gains": audio_gains,
        "effects": {
            "echo_enabled": tx_effects["echo_enabled"],
            "echo_profile": tx_effects["echo_profile"],
            "echo_delay_ms": tx_effects["echo_delay_ms"],
            "echo_intensity": round(tx_effects["echo_intensity"] * 100),
            "roger_enabled": tx_effects["roger_enabled"],
            "roger_style": tx_effects["roger_style"],
            "roger_pre_gap_ms": tx_effects["roger_pre_gap_ms"],
        },
        "ft8": ft8_payload(drain),
        "sstv": {
            **sstv_rx.snapshot(drain),
            "tx_active": sstv_tx["active"],
            "tx_progress": sstv_tx["progress"],
            "tx_status": sstv_tx["status"],
        },
    }


def ft8_payload(drain: bool) -> dict:
    # la liste des stations n'est envoyée que lorsqu'elle change (ou à un nouveau navigateur)
    full = not drain or ft8.version != _ft8_sent["version"]
    if drain:
        _ft8_sent["version"] = ft8.version
    snap = ft8.snapshot(full)
    snap["freqs"] = FT8_FREQS
    snap["op"] = ft8_op.snapshot()
    snap["slot_parity"] = int(ft8_clock.now() // SLOT_S) % 2
    if drain:
        rows = []
        while ft8.wf_rows:
            rows.append(base64.b64encode(ft8.wf_rows.popleft()).decode())
        snap["wf"] = rows
    return snap


async def broadcast(payload: dict):
    dead = []
    for ws in list(clients):
        try:
            await asyncio.wait_for(ws.send_json(payload), timeout=1.0)
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)


async def poller():
    while True:
        t0 = time.monotonic()
        try:
            await poll_radio_once()
            payload = build_status()
            if clients:
                await broadcast(payload)
        except Exception as e:
            log.exception("Erreur de lecture du poste : %s", e)
        await asyncio.sleep(max(0.02, POLL_INTERVAL_S - (time.monotonic() - t0)))


async def set_asc(enabled: bool):
    if enabled == asc.enabled:
        return
    if enabled:
        r = await cat.cmd("AG0")
        if r.startswith("AG0") and r[3:].isdigit():
            radio["saved_af"] = r[3:]
        await cat.cmd("AG0000")
        await cat.cmd("SQ0000")
        asc._floor, asc._hold = None, 0
        asc.enabled = True
    else:
        asc.enabled = False
        await cat.cmd(f"AG0{radio['saved_af']}")
        await cat.cmd(f"SQ0{radio['squelch']:03d}")


# ---------------------------------------------------------------------------
# Réouverture automatique des cartes son (poste éteint/rallumé, USB rebranché…)
# ---------------------------------------------------------------------------
audio_names = {"rx": "", "tx": ""}
audio_recovery = {"last": 0.0, "count": 0}


def _dev_name(idx) -> str:
    try:
        return str(sd.query_devices(idx)["name"])
    except Exception:
        return ""


def _find_by_name(name: str, kind: str):
    if not name:
        return None
    try:
        hostapis = sd.query_hostapis()
        for idx, dev in enumerate(sd.query_devices()):
            if AUDIO_HOSTAPI not in hostapis[dev["hostapi"]]["name"]:
                continue
            ch = dev["max_input_channels"] if kind == "input" else dev["max_output_channels"]
            if ch > 0 and str(dev["name"]) == name:
                return idx
    except Exception:
        pass
    return None


async def recover_audio(reason: str, force: bool = False):
    if not force and time.monotonic() - audio_recovery["last"] < 30:
        return
    audio_recovery["last"] = time.monotonic()
    audio_recovery["count"] += 1
    log.warning("Audio : %s — réouverture des cartes son", reason)
    set_message(f"Audio : {reason} — réouverture des cartes son…")
    if ptt.active:
        await ptt.release("audio")
    names = {"rx": audio_names["rx"] or _dev_name(rx_device["id"]),
             "tx": audio_names["tx"] or _dev_name(tx_device["id"])}
    await close_peer_connections()

    def work():
        tx_out.close()
        ft8.stop_stream()
        capture_hub.close_all()
        try:
            sd._terminate()          # relit la liste des cartes son de Windows
            sd._initialize()
        except Exception as e:
            log.warning("PortAudio : réinitialisation impossible (%s)", e)
        rx = _find_by_name(names["rx"], "input")
        tx = _find_by_name(names["tx"], "output")
        rx = resolve_usb_audio_device(rx if rx is not None else rx_device["id"], "input")
        tx = resolve_usb_audio_device(tx if tx is not None else tx_device["id"], "output")
        rx_device["id"], tx_device["id"] = rx, tx
        tx_out.ensure(tx)
        if ft8.enabled:
            ft8.start(rx)
        return rx, tx

    try:
        rx, tx = await asyncio.to_thread(work)
        audio_names["rx"], audio_names["tx"] = _dev_name(rx), _dev_name(tx)
        set_message(f"Audio rouvert : RX « {audio_names['rx']} », TX « {audio_names['tx']} ». "
                    "Rechargez la page si le son du navigateur ne revient pas.")
        log.info("Audio rouvert : RX %s (%s), TX %s (%s)", rx, audio_names["rx"], tx, audio_names["tx"])
    except Exception as e:
        log.exception("Audio : réouverture impossible")
        set_message(f"Audio : réouverture impossible ({e}). Vérifiez le câble USB puis rechargez la page.")


async def audio_watchdog():
    """Détecte une entrée audio RX morte (plus d'appels, ou silence numérique parfait)."""
    while True:
        await asyncio.sleep(2.0)
        try:
            if not ft8.enabled or ft8.stream is None or ptt.active:
                continue
            now = time.monotonic()
            if ft8.last_cb and now - ft8.last_cb > 5.0:
                await recover_audio("l'entrée audio RX ne répond plus")
            elif ft8.zero_since and now - ft8.zero_since > 20.0:
                await recover_audio("l'entrée audio RX ne reçoit que du silence")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Surveillance audio : %s", e)


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
async def close_peer_connections():
    for pc in list(pcs):
        mic_task = getattr(pc, "mic_task", None)
        if mic_task is not None and not mic_task.done():
            mic_task.cancel()
            try:
                await mic_task
            except asyncio.CancelledError:
                pass
        track = getattr(pc, "rx_track", None)
        if track is not None:
            track.stop()
        await pc.close()
        pcs.discard(pc)


def _quiet_connection_reset(loop, context):
    """Windows : un navigateur qui ferme brutalement sa connexion n'est pas une erreur."""
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    loop.default_exception_handler(context)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    asyncio.get_running_loop().set_exception_handler(_quiet_connection_reset)
    await asyncio.to_thread(cat.connect, cat.port, cat.baud)
    tasks = [asyncio.create_task(poller()), asyncio.create_task(ptt.watchdog()), asyncio.create_task(ft8_tx_loop()),
             asyncio.create_task(audio_watchdog())]
    threading.Thread(target=ntp_loop, daemon=True, name="ntp").start()
    if not REMOTE_TOKEN:
        log.warning("Aucun REMOTE_TOKEN : toute personne sur le réseau local peut ouvrir la page.")
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await ptt.release()
        await set_asc(False)
        monitor.stop()
        ft8.stop_stream()
        tx_out.close()
        await close_peer_connections()
        cat.close()


app = FastAPI(lifespan=lifespan)


def token_ok(token: str | None) -> bool:
    return not REMOTE_TOKEN or secrets.compare_digest(token or "", REMOTE_TOKEN)


SESSION_COOKIE = "ftx1_session"


def access_ok(host: str | None, token: str | None, cookie: str | None) -> bool:
    """Réseau local : comme avant (REMOTE_TOKEN facultatif).
    Internet / Tailscale : seulement si la coche est active ET connecté avec le mot de passe."""
    if is_lan_client(host):
        return token_ok(token)
    if not remote_cfg["enabled"] or not remote_cfg["hash"]:
        return False
    exp = remote_sessions.get(cookie or "")
    return bool(exp and exp > time.time())


_I18N_CACHE: dict = {}


def load_translations() -> str:
    """Lit traductions.tsv (fr, en, de, it, es, pt) et le renvoie en JSON pour la page."""
    path = RES_DIR / "traductions.tsv"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "null"
    if _I18N_CACHE.get("mtime") != mtime:
        cols, rows = [], []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            cells = line.split("\t")
            if not cols:
                cols = [c.strip() for c in cells]
                continue
            rows.append([c.strip() for c in cells] + [""] * (len(cols) - len(cells)))
        _I18N_CACHE.update(mtime=mtime, json=json.dumps({"cols": cols, "rows": rows}, ensure_ascii=False).replace("</", "<\\/"))
    return _I18N_CACHE["json"]


def require_token(request: Request):
    host = request.client.host if request.client else None
    token = request.query_params.get("token") or request.headers.get("x-token")
    if not access_ok(host, token, request.cookies.get(SESSION_COOKIE)):
        raise HTTPException(status_code=401, detail="Accès refusé")


def tx_permitted_from(host: str | None) -> bool:
    return not LOCAL_TX_ONLY or is_local_client(host)


LOGIN_PAGE = """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>LOCAL REMOTE FTX-1 — connexion</title>
<style>body{background:#121212;color:#ddd;font-family:monospace;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.b{background:#1e1e1e;border:1px solid #00aa77;border-radius:10px;padding:24px;width:min(340px,90vw)}
h1{color:#00ff88;font-size:1.1em;margin:0 0 14px}input,button{width:100%;box-sizing:border-box;padding:10px;margin-top:8px;font:inherit;border-radius:6px}
input{background:#222;color:#fff;border:1px solid #555}button{background:#00664a;color:#00ff88;border:1px solid #00ff88;font-weight:bold;cursor:pointer}
.e{color:#ff6666;margin-top:10px}.s{color:#888;font-size:.8em;margin-top:12px}</style></head><body>
<form class="b" method="post" action="/login"><h1>📻 LOCAL REMOTE FTX-1</h1>
<div>Connexion à distance (écoute seule)</div>
<input type="password" name="password" placeholder="Mot de passe" autofocus autocomplete="current-password">
<button type="submit">Se connecter</button>__ERR__
<div class="s">L'émission reste réservée au réseau local de la station.</div></form></body></html>"""

DISABLED_PAGE = """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><title>Accès refusé</title></head>
<body style="background:#121212;color:#ddd;font-family:monospace;padding:30px">
<h2 style="color:#ff6666">Accès depuis Internet désactivé</h2>
<p>Activez « Autoriser la connexion depuis Internet » dans Réglages, depuis le réseau local de la station.</p></body></html>"""


@app.get("/")
async def get_ui(request: Request):
    host = request.client.host if request.client else None
    if not is_lan_client(host) and not access_ok(host, None, request.cookies.get(SESSION_COOKIE)):
        if not remote_cfg["enabled"] or not remote_cfg["hash"]:
            return HTMLResponse(DISABLED_PAGE, status_code=403)
        return HTMLResponse(LOGIN_PAGE.replace("__ERR__", ""), status_code=401)
    require_token(request)
    html = (RES_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("/*__I18N__*/null", load_translations(), 1))


@app.post("/login")
async def remote_login(request: Request):
    from urllib.parse import parse_qs
    host = (request.client.host if request.client else "") or "?"
    if not remote_cfg["enabled"] or not remote_cfg["hash"]:
        return HTMLResponse(DISABLED_PAGE, status_code=403)
    fail = login_fail.get(host, [0, 0.0])
    if fail[1] > time.time():
        return HTMLResponse(LOGIN_PAGE.replace("__ERR__", '<div class="e">Trop d\'essais : réessayez dans 15 min.</div>'),
                            status_code=429)
    body = (await request.body())[:4096].decode("utf-8", "ignore")
    password = (parse_qs(body).get("password") or [""])[0]
    if not remote_password_ok(password):
        fail[0] += 1
        if fail[0] >= 5:
            fail[:] = [0, time.time() + 900]
        login_fail[host] = fail
        log.warning("Connexion à distance refusée depuis %s", host)
        await asyncio.sleep(1.0)
        return HTMLResponse(LOGIN_PAGE.replace("__ERR__", '<div class="e">Mot de passe incorrect.</div>'), status_code=401)
    login_fail.pop(host, None)
    sid = secrets.token_urlsafe(32)
    now = time.time()
    for k in [k for k, v in remote_sessions.items() if v < now]:
        del remote_sessions[k]
    remote_sessions[sid] = now + REMOTE_SESSION_DAYS * 86400
    log.info("Connexion à distance acceptée depuis %s", host)
    resp = Response(status_code=303, headers={"Location": "/"})
    resp.set_cookie(SESSION_COOKIE, sid, max_age=REMOTE_SESSION_DAYS * 86400, httponly=True,
                    secure=True, samesite="strict")
    return resp


@app.get("/com-ports")
async def list_com_ports(request: Request):
    require_token(request)
    ports = [{"device": p.device, "description": p.description}
             for p in serial.tools.list_ports.comports()]
    return {"ports": ports, "current_port": cat.port, "current_baud": cat.baud,
            "connected": cat.connected}


@app.post("/set-com")
async def change_com_port(request: Request):
    require_token(request)
    params = await request.json()
    port = str(params.get("port") or DEFAULT_SERIAL_PORT)
    baud = int(params.get("baud", DEFAULT_BAUD_RATE))
    ok, msg = await asyncio.to_thread(cat.connect, port, baud)
    return {"connected": ok, "message": msg}


@app.get("/ft8/log")
async def ft8_log_list(request: Request):
    """Liste des QSO enregistrés dans ft8_log.adi (le plus récent d'abord)."""
    require_token(request)
    path = ft8_op.log.path
    if not path.exists():
        return {"qsos": [], "file": path.name}
    text = await asyncio.to_thread(path.read_text, "utf-8", "ignore")
    my_grid = ft8_settings.get("my_grid", "")
    out = []
    for r in parse_adif(text):
        d, t = r.get("QSO_DATE", ""), r.get("TIME_ON", "")
        grid = r.get("GRIDSQUARE", "").strip()
        km = az = None
        if grid and my_grid:
            try:
                km, az = distance_bearing(my_grid[:4], grid[:4])
            except Exception:
                pass
        out.append({
            "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else d,
            "time": f"{t[:2]}:{t[2:4]}" if len(t) >= 4 else t,
            "call": r.get("CALL", "").strip(), "grid": grid, "km": km, "az": az,
            "band": r.get("BAND", "").strip(), "freq": r.get("FREQ", "").strip(), "mode": r.get("MODE", "").strip(),
            "sent": r.get("RST_SENT", "").strip(), "rcvd": r.get("RST_RCVD", "").strip(),
            "pwr": r.get("TX_PWR", "").strip(),
        })
    out.sort(key=lambda q: (q["date"], q["time"]), reverse=True)
    return {"qsos": out, "file": path.name}


@app.get("/ft8/log.adi")
async def ft8_log_download(request: Request):
    require_token(request)
    path = ft8_op.log.path
    data = await asyncio.to_thread(path.read_bytes) if path.exists() else b""
    return Response(content=data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{path.name}"'})


@app.get("/audio-devices")
async def list_audio_devices(request: Request):
    require_token(request)
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    inputs, outputs = [], []
    for idx, dev in enumerate(devices):
        if AUDIO_HOSTAPI not in hostapis[dev["hostapi"]]["name"]:
            continue
        if dev["max_input_channels"] > 0:
            inputs.append({"id": idx, "name": dev["name"]})
        if dev["max_output_channels"] > 0:
            outputs.append({"id": idx, "name": dev["name"]})
    resolved_rx = resolve_usb_audio_device(DEFAULT_RX_DEVICE, "input")
    resolved_tx = resolve_usb_audio_device(DEFAULT_TX_DEVICE, "output")
    return {"inputs": inputs, "outputs": outputs,
            "default_rx": resolved_rx, "default_tx": resolved_tx,
            "monitor": monitor.device}


@app.post("/set-monitor")
async def set_monitor_output(request: Request):
    require_token(request)
    params = await request.json()
    try:
        await asyncio.to_thread(monitor.set_device, params.get("device_id", "none"))
    except Exception as e:
        return {"status": "error", "message": str(e)}
    return {"status": "ok", "device": monitor.device}


@app.post("/sstv-tx")
async def transmit_sstv_image(request: Request):
    require_token(request)
    if not tx_permitted_from(request.client.host if request.client else None):
        return {"ok": False, "error": "Émission refusée : uniquement depuis le réseau local"}
    params = await request.json()
    mode_code = int(params.get("mode", 44))
    if mode_code not in SSTV_MODES:
        return {"ok": False, "error": "Mode SSTV inconnu"}
    spec = SSTV_MODES[mode_code]
    w, h = spec["w"], spec["h"]
    try:
        rgb_bytes = base64.b64decode(params["rgb_b64"])
    except Exception:
        return {"ok": False, "error": "Image illisible"}
    if len(rgb_bytes) != w * h * 3:
        return {"ok": False, "error": "Dimensions d'image invalides"}
    if band_max_power(radio["freq"]) is None:
        return {"ok": False, "error": "Émission interdite sur cette fréquence"}
    if ptt.active:
        return {"ok": False, "error": "Émission déjà en cours"}

    sstv_tx.update(status=f"Encodage {spec['name']}…", progress=0)
    pcm = await asyncio.to_thread(sstv_encoder.encode_image, rgb_bytes, w, h, mode_code)
    duration = len(pcm) / SAMPLE_RATE
    if duration > protections["max_tx_seconds"]:
        return {"ok": False, "error": f"Image trop longue ({duration:.0f} s) pour le temps d'émission max "
                                      f"({protections['max_tx_seconds']:.0f} s) — augmentez-le dans Réglages"}
    ok, msg = await ptt.start("sstv")
    if not ok:
        sstv_tx["status"] = msg
        return {"ok": False, "error": msg}
    sstv_tx["task"] = asyncio.create_task(run_sstv_transmission(pcm, spec["name"]))
    return {"ok": True, "duration_s": round(duration, 1)}


@app.post("/sstv-tx-stop")
async def stop_sstv_transmission(request: Request):
    require_token(request)
    if ptt.active and ptt.source == "sstv":
        await ptt.release()
    sstv_tx["status"] = "Émission SSTV arrêtée."
    return {"ok": True}


@app.post("/kiwisdr-sstv")
async def import_kiwisdr_sstv(request: Request):
    require_token(request)
    params = await request.json()
    host = str(params.get("host", "")).strip().rstrip("/")
    if not host:
        return {"ok": False, "error": "Adresse KiwiSDR vide"}
    if not host.startswith(("http://", "https://")):
        host = f"http://{host}"

    def fetch_dx():
        with urllib.request.urlopen(f"{host}/dx.json", timeout=4.0) as resp:
            return json.loads(resp.read(2_000_000).decode("utf-8", errors="ignore"))

    try:
        dx_data = await asyncio.to_thread(fetch_dx)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    found = []
    for entry in dx_data if isinstance(dx_data, list) else []:
        if not (isinstance(entry, list) and len(entry) >= 3):
            continue
        try:
            freq_khz = float(entry[0])
        except (TypeError, ValueError):
            continue
        mode_str, label = str(entry[1]).upper(), str(entry[2])
        if "SSTV" in label.upper() or "SSTV" in mode_str:
            m_code = "1" if "LSB" in mode_str else ("4" if "FM" in mode_str else "2")
            found.append({"freq": int(round(freq_khz * 1000)), "mode": m_code,
                          "label": f"{freq_khz / 1000:.3f} MHz - {label}"})
    return {"ok": True, "items": found}


@app.post("/offer")
async def webrtc_offer(request: Request):
    require_token(request)
    params = await request.json()
    raw_rx = params.get("rx_device", DEFAULT_RX_DEVICE)
    raw_tx = params.get("tx_device", DEFAULT_TX_DEVICE)
    rx_dev = resolve_usb_audio_device(int(raw_rx) if raw_rx is not None and str(raw_rx).isdigit() else DEFAULT_RX_DEVICE, "input")
    tx_dev = resolve_usb_audio_device(int(raw_tx) if raw_tx is not None and str(raw_tx).isdigit() else DEFAULT_TX_DEVICE, "output")
    tx_device["id"] = tx_dev
    audio_names["rx"], audio_names["tx"] = _dev_name(rx_dev), _dev_name(tx_dev)
    if rx_dev != rx_device["id"]:
        rx_device["id"] = rx_dev
        if ft8.enabled:
            msg = await asyncio.to_thread(ft8_set_enabled, True)
            if msg:
                set_message(msg)

    await close_peer_connections()
    try:
        await asyncio.to_thread(tx_out.ensure, tx_dev)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Carte son TX {tx_dev} : {e}")

    pc = RTCPeerConnection()
    pcs.add(pc)
    try:
        rx_track = YaesuRxTrack(rx_dev)
    except Exception as e:
        pcs.discard(pc)
        await pc.close()
        raise HTTPException(status_code=500, detail=f"Carte son RX {rx_dev} : {e}")
    pc.rx_track = rx_track
    pc.addTrack(rx_track)

    pc.mic_task = None

    @pc.on("track")
    def on_track(track):
        if track.kind == "audio":
            if pc.mic_task and not pc.mic_task.done():
                pc.mic_task.cancel()
            pc.mic_task = keep_task(receive_mic(track))

    @pc.on("connectionstatechange")
    async def on_state_change():
        if pc.connectionState in ("failed", "closed", "disconnected"):
            if ptt.active and ptt.source == "ptt":
                await ptt.release("Liaison audio interrompue")
            if pc.mic_task and not pc.mic_task.done():
                pc.mic_task.cancel()
            rx_track.stop()
            await pc.close()
            pcs.discard(pc)

    await pc.setRemoteDescription(RTCSessionDescription(sdp=params["sdp"], type=params["type"]))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}


async def handle_action(ws: WebSocket, data: dict):
    act = data.get("action")
    client_host = ws.client.host if ws.client else None

    if act == "ptt":
        if data.get("value"):
            if not tx_permitted_from(client_host):
                set_message("Émission refusée : uniquement depuis le réseau local")
                return
            ok, msg = await ptt.start("ptt", ws)
            if not ok and msg != "Émission déjà en cours":
                set_message(msg)
        elif ptt.active and ptt.source == "ptt" and ptt.owner is ws:
            await ptt.release(with_roger=True)
        return
    if act == "ptt_heartbeat":
        ptt.keepalive(ws)
        return

    if act in ("set_freq", "set_band"):
        if ptt.active:
            return
        if ft8_op.partner or ft8_op.cq_running or ft8_op.auto_call:
            ft8_op.abandon()
        freq = int(float(data.get("value", data.get("freq", 0))))
        if not FREQ_MIN_HZ <= freq <= FREQ_MAX_HZ:
            set_message(f"Fréquence hors limites ({FREQ_MIN_HZ}-{FREQ_MAX_HZ} Hz)")
            return
        await cat.cmd(f"FA{freq:09d}")
        radio["freq"] = freq
        mode = str(data.get("mode", ""))
        if act == "set_band" and mode in MODES:
            await cat.cmd(f"MD0{mode}")
            radio["mode"] = mode
    elif act == "set_mode":
        mode = str(data.get("value", ""))
        if mode in MODES and not ptt.active:
            await cat.cmd(f"MD0{mode}")
            radio["mode"] = mode
    elif act == "set_power":
        cap = band_max_power(radio["freq"]) or 100
        pwr = max(POWER_MIN_W, min(cap, int(float(data["value"]))))
        await cat.cmd(f"PC{cat.pc_prefix}{pwr:03d}")
        radio["power"] = pwr
    elif act == "set_squelch":
        await set_asc(False)
        sql = max(0, min(100, int(float(data["value"]))))
        await cat.cmd(f"SQ0{sql:03d}")
        radio["squelch"] = sql
    elif act == "set_asc":
        await set_asc(bool(data.get("value")))
    elif act == "set_mic_gain":
        mg = max(0, min(100, int(float(data["value"]))))
        await cat.cmd(f"MG{mg:03d}")
        radio["mic_gain"] = mg
    elif act == "set_rx_gain":
        audio_gains["rx"] = max(0.5, min(25.0, float(data["value"])))
        await asyncio.to_thread(save_settings)
    elif act == "set_tx_gain":
        audio_gains["tx"] = max(0.1, min(4.0, float(data["value"])))
        await asyncio.to_thread(save_settings)
    elif act == "set_echo":
        tx_effects["echo_enabled"] = bool(data.get("value"))
        if not tx_effects["echo_enabled"]:
            tx_out.reset_echo()
        await asyncio.to_thread(save_settings)
    elif act == "set_echo_profile":
        prof = str(data.get("profile", "sadelta_std"))
        if prof in ECHO_PROFILES:
            tx_effects["echo_profile"] = prof
            tx_out.reset_echo()
            await asyncio.to_thread(save_settings)
    elif act == "set_echo_params":
        tx_effects["echo_delay_ms"] = max(60, min(420, int(data.get("delay_ms", 160))))
        pct = max(0, min(85, int(data.get("intensity_pct", 42))))
        tx_effects["echo_intensity"] = pct / 100.0
        await asyncio.to_thread(save_settings)
    elif act == "set_roger":
        tx_effects["roger_enabled"] = bool(data.get("value"))
        await asyncio.to_thread(save_settings)
    elif act == "set_roger_style":
        style_val = str(data.get("style", "sweep"))
        if style_val in ROGER_STYLES:
            tx_effects["roger_style"] = style_val
            await asyncio.to_thread(save_settings)
    elif act == "set_roger_gap":
        tx_effects["roger_pre_gap_ms"] = max(0, min(2000, int(data.get("pre_gap_ms", 450))))
        await asyncio.to_thread(save_settings)
    elif act == "set_protections":
        protections["max_swr"] = max(1.5, min(6.0, float(data.get("max_swr", DEFAULT_MAX_SWR))))
        protections["max_tx_seconds"] = max(15.0, min(600.0, float(data.get("max_tx_seconds", DEFAULT_MAX_TX_SECONDS))))
        await asyncio.to_thread(save_settings)
    elif act == "reset_settings":
        await asyncio.to_thread(reset_to_defaults)
        set_message("Réglages réinitialisés par défaut")
        await broadcast(build_status(drain=False))
    elif act == "set_antenna":
        ant = str(data.get("value", ""))
        if ant not in ("1", "2"):
            return
        if ptt.active:
            set_message("Changement d'antenne impossible pendant une émission")
            return
        cmd = f"{ANT_SELECT_EX}{'1' if ant == '2' else '0'}"
        resp = await cat.cmd(cmd)
        log.info("CAT %s -> %r", cmd, resp)
        if resp.startswith("?"):
            set_message("Le poste refuse le changement d'antenne")
        else:
            radio["antenna"] = ant
    elif act == "set_tuner":
        state = int(data.get("value", 0))
        if not cat.connected:
            set_message("Tuner : port CAT non connecté")
        elif state in (0, 1):
            cmd = f"AC{tuner_p1()}0{state}"
            resp = await cat.cmd(cmd)
            log.info("CAT %s -> %r", cmd, resp)
            if resp.startswith("?"):
                set_message(f"Le poste refuse {cmd} (voir TUNER_P1 dans server.py)")
            else:
                radio["tuner_state"] = state
        elif state == 2:
            if not tx_permitted_from(client_host):
                set_message("TUNE refusé : uniquement depuis le réseau local")
            elif band_max_power(radio["freq"]) is None:
                set_message("TUNE bloqué : fréquence hors des bandes autorisées")
            elif ptt.active:
                set_message("TUNE impossible pendant une émission")
            else:
                on_cmd, tune_cmd = f"AC{tuner_p1()}01", f"AC{tuner_p1()}03"
                r1 = await cat.cmd(on_cmd)
                await asyncio.sleep(0.12)
                r2 = await cat.cmd(tune_cmd)
                log.info("CAT TUNE %s -> %r, %s -> %r", on_cmd, r1, tune_cmd, r2)
                if r1.startswith("?") or r2.startswith("?"):
                    set_message(f"Le poste refuse l'accord ({tune_cmd}) : vérifiez le type de tuner "
                                f"(TUNER_P1 dans server.py, menu TUNER TYPE du poste)")
                else:
                    radio["tuner_state"] = 2
                    radio["tune_t0"] = time.monotonic()
                    radio["tune_swr_raw"] = 0
                    set_message("Accord en cours…", 5)
    elif act == "ft8_enable":
        await ft8_enable(bool(data.get("value")))
    elif act == "ft8_config":
        engine = str(data.get("engine", ft8_settings["engine"]))
        if engine in ("ft8lib", "jt9"):
            ft8_settings["engine"] = engine
        ft8_settings["jt9_path"] = str(data.get("jt9_path", ft8_settings["jt9_path"])).strip()[:260]
        call = str(data.get("my_call", ft8_settings["my_call"])).strip().upper()
        if re.fullmatch(r"[A-Z0-9/]{3,12}", call):
            ft8_settings["my_call"] = call
        grid = str(data.get("my_grid", ft8_settings["my_grid"])).strip().upper()
        if re.fullmatch(r"[A-R]{2}[0-9]{2}([A-X]{2})?", grid):
            ft8_settings["my_grid"] = grid
        if "psk_report" in data:
            ft8_settings["psk_report"] = bool(data["psk_report"])
        if "auto_log" in data:
            ft8_settings["auto_log"] = bool(data["auto_log"])
        if "max_tries" in data:
            ft8_settings["max_tries"] = max(1, min(15, int(data["max_tries"])))
        if "watchdog_min" in data:
            ft8_settings["watchdog_min"] = max(1, min(60, int(data["watchdog_min"])))
            ft8_op.touch()
        ft8.engine_msg = ""
        ok, msg = await asyncio.to_thread(ft8.engine_check)
        ft8.engine_msg = msg
        set_message(("✓ " if ok else "✗ ") + msg, 8)
        await asyncio.to_thread(save_settings)
    elif act.startswith("ft8_") and act in FT8_TX_ACTIONS:
        await ft8_tx_action(act, data, client_host)
    elif act == "audio_reset":
        keep_task(recover_audio("réouverture demandée", force=True))
    elif act == "ft8_touch":
        ft8_op.touch()
    elif act == "ft8_dismiss":
        ft8_op.dismiss_caller(str(data.get("call", "")))
    elif act == "ft8_tx_offset":
        if data.get("auto"):
            ft8_settings["tx_offset_auto"] = True
        else:
            ft8_settings["tx_offset"] = max(200, min(2900, int(data.get("value", 1500))))
            ft8_settings["tx_offset_auto"] = False
        ft8_op.touch()
        save_settings()
    elif act == "remote_config":
        if not is_lan_client(client_host):
            set_message("Réglage de l'accès à distance : uniquement depuis le réseau local")
            return
        pw = str(data.get("password") or "")
        if pw:
            if len(pw) < 8:
                set_message("Mot de passe trop court (8 caractères minimum)")
                return
            remote_cfg["salt"] = secrets.token_hex(16)
            remote_cfg["hash"] = _pw_hash(pw, remote_cfg["salt"])
            remote_sessions.clear()                      # nouveau mot de passe : tout le monde se reconnecte
        enabled = bool(data.get("enabled"))
        if enabled and not remote_cfg["hash"]:
            set_message("Choisissez d'abord un mot de passe (8 caractères minimum)")
            enabled = False
        remote_cfg["enabled"] = enabled
        if not enabled:
            remote_sessions.clear()
            for ws in list(clients):                     # coupe les connexions à distance en cours
                h = ws.client.host if ws.client else None
                if not is_lan_client(h):
                    try:
                        await ws.close(code=4401)
                    except Exception:
                        pass
        save_settings()
        set_message("Accès depuis Internet " + ("activé (écoute seule)" if enabled else "désactivé"))
    elif act == "ft8_auto_limits":
        if "minutes" in data:
            ft8_settings["auto_stop_min"] = max(0, min(600, int(data.get("minutes") or 0)))
        if "qsos" in data:
            ft8_settings["auto_stop_qsos"] = max(0, min(500, int(data.get("qsos") or 0)))
        ft8_op.touch()
        save_settings()
    elif act == "ft8_auto_mode":
        if data.get("value") in ("strong", "far"):
            ft8_settings["auto_mode"] = data["value"]
            ft8_op.touch()
            save_settings()
    elif act == "ft8_max_tries":
        ft8_settings["max_tries"] = max(1, min(15, int(data.get("value", 4))))
        ft8_op.touch()
        save_settings()
    elif act == "ft8_tx_level":
        ft8_settings["tx_level"] = max(1, min(100, int(data.get("value", 30))))
        save_settings()
    elif act == "ft8_clear":
        ft8.stations.clear()
        ft8.decodes.clear()
        ft8.version += 1
    elif act == "sstv_toggle":
        sstv_rx.set_enabled(bool(data.get("value")))
    elif act == "sstv_mode":
        sstv_rx.set_mode(int(data.get("value", 0)))
    elif act == "sstv_clear":
        sstv_rx.clear()


FT8_TX_ACTIONS = {"ft8_call", "ft8_cq", "ft8_stop_cq", "ft8_auto", "ft8_halt", "ft8_resend",
                  "ft8_abandon", "ft8_log_now", "ft8_pick_box"}


async def ft8_tx_action(act: str, data: dict, client_host: str | None):
    # Halt / Abandon / Stop toujours permis (sécurité) ; tout ce qui fait émettre : réseau local uniquement
    if act in ("ft8_halt", "ft8_abandon", "ft8_stop_cq") or (act == "ft8_auto" and not data.get("value")):
        if act == "ft8_halt":
            ft8_op.halt()
        elif act == "ft8_abandon":
            ft8_op.abandon()
        elif act == "ft8_stop_cq":
            ft8_op.stop_cq()
        else:
            ft8_op.set_auto_call(False)
        if act != "ft8_stop_cq" and ptt.active and ptt.source == "ft8":
            await ptt.release()
        return
    if act == "ft8_log_now":
        err = ft8_op.log_now()
        if err:
            set_message(err)
        return
    if not tx_permitted_from(client_host):
        set_message("Émission FT8 refusée : uniquement depuis le réseau local")
        return
    if not ft8.enabled:
        set_message("Démarrez d'abord la réception FT8")
        return
    if band_max_power(radio["freq"]) is None:
        set_message("Émission FT8 interdite sur cette fréquence (bandes HB3)")
        return
    err = ""
    if act == "ft8_call":
        err = ft8_op.call_station(str(data.get("call", "")))
    elif act == "ft8_cq":
        p = data.get("parity")
        err = ft8_op.start_cq(int(p) if p in (0, 1, "0", "1") else None)
    elif act == "ft8_auto":
        err = ft8_op.set_auto_call(True)
    elif act == "ft8_resend":
        err = ft8_op.resend()
    elif act == "ft8_pick_box":
        err = ft8_op.pick_box(int(data.get("index", -1)))
    if err:
        set_message(err)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    ws_host = websocket.client.host if websocket.client else None
    if not access_ok(ws_host, websocket.query_params.get("token"), websocket.cookies.get(SESSION_COOKIE)):
        await websocket.close(code=4401)
        return
    clients.add(websocket)
    try:
        await websocket.send_json(build_status(drain=False))
        while True:
            data = await websocket.receive_json()
            try:
                await handle_action(websocket, data)
            except (KeyError, ValueError, TypeError) as e:
                log.warning("Commande invalide %s : %s", data, e)
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(websocket)
        if ptt.active and ptt.source == "ptt" and ptt.owner is websocket:
            await ptt.release("Sécurité TX : navigateur déconnecté")
        if not clients and asc.enabled:
            await set_asc(False)


def ensure_certificate(cert: Path, key: Path) -> bool:
    """Crée un certificat HTTPS auto-signé s'il manque (le micro du téléphone exige HTTPS)."""
    if cert.exists() and key.exists():
        return True
    try:
        import datetime
        import socket
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        names: list = [x509.DNSName("localhost"), x509.DNSName(socket.gethostname())]
        ips = {"127.0.0.1"}
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 9))          # adresse de test : rien n'est envoyé
                ips.add(s.getsockname()[0])
        except OSError:
            pass
        names += [x509.IPAddress(ipaddress.ip_address(i)) for i in sorted(ips)]
        pkey = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "LOCAL REMOTE FTX-1")])
        now = datetime.datetime.now(datetime.timezone.utc)
        crt = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
               .public_key(pkey.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=3650))
               .add_extension(x509.SubjectAlternativeName(names), critical=False)
               .sign(pkey, hashes.SHA256()))
        key.write_bytes(pkey.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
        cert.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
        try:
            os.chmod(key, 0o600)
        except OSError:
            pass
        log.info("Certificat HTTPS créé (%s)", ", ".join(sorted(ips)))
        return True
    except Exception as e:
        log.warning("Certificat HTTPS impossible à créer (%s) : démarrage en http", e)
        return False


def self_check() -> int:
    """« --check » : vérifie que tout ce qu'il faut est présent (utilisé par la fabrication de l'.exe)."""
    import numpy as np_
    import ft8_tx
    from ft8_engine import decimate_48k_to_12k, decode_with_ft8lib
    print("index.html :", (RES_DIR / "index.html").exists())
    print("PortAudio :", sd.get_portaudio_version()[1])
    import aiortc
    import av
    print("aiortc", aiortc.__version__, "/ av", av.__version__)
    sig = np_.zeros(15 * 48000, dtype=np_.float32)
    a = ft8_tx.build_audio("CQ K1ABC FN42", 1500, 48000)
    sig[24000:24000 + len(a)] = a
    found = [d["msg"] for d in decode_with_ft8lib(decimate_48k_to_12k(sig))]
    print("FT8 encodage + décodage :", found)
    ok = (RES_DIR / "index.html").exists() and "CQ K1ABC FN42" in found
    print("CONTRÔLE", "OK" if ok else "ÉCHEC")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(self_check())
    import uvicorn
    cert, key = BASE_DIR / "cert.pem", BASE_DIR / "key.pem"
    https = ensure_certificate(cert, key)
    log.info("Page : %s://<ip-du-pc>:8000  (port CAT par défaut : %s, audio : %s)",
             "https" if https else "http", DEFAULT_SERIAL_PORT, AUDIO_HOSTAPI)
    if getattr(sys, "frozen", False) and "--no-browser" not in sys.argv:
        import threading
        import webbrowser
        threading.Timer(2.5, lambda: webbrowser.open(f"{'https' if https else 'http'}://localhost:8000")).start()
    if https:
        uvicorn.run(app, host="0.0.0.0", port=8000, ssl_certfile=str(cert), ssl_keyfile=str(key))
    else:
        uvicorn.run(app, host="0.0.0.0", port=8000)
