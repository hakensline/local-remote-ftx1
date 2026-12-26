"""
Réception FT8 pour LOCAL REMOTE FTX-1

- Horloge : heure NTP (sans toucher à Windows) + recalage fin sur le DT des stations reçues
- Capture de l'audio du poste par tranches de 15 s calées sur l'heure UTC
- Décodage au choix :
    "ft8lib" : paquet Python (pip install ft8lib), aucun autre logiciel nécessaire
    "jt9"    : décodeur de WSJT-X (jt9.exe), chemin configurable ou recherché automatiquement
- Tableau « une ligne par station » (indicatif, dB, locator, distance, dernier message)
"""
import logging
import math
import os
import re
import shutil
import socket
import importlib
import statistics
import sys
import struct
import subprocess
import tempfile
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np

log = logging.getLogger("ftx1.ft8")

SLOT_S = 15.0
FS_IN = 48000
FS_DEC = 12000
NTP_SERVERS = ("ch.pool.ntp.org", "pool.ntp.org", "time.windows.com")
NTP_EPOCH = 2208988800          # 1900 -> 1970
STATION_TTL_S = 180             # une station disparaît après 3 min sans nouvelles
DT_ADJUST_MIN = 0.12            # recalage si le DT médian dépasse 0,12 s
DT_CORR_MAX = 2.0
DECODE_AT_S = 14.2              # décodage anticipé : on répond dès la tranche suivante
WF_BINS = 512                   # chute d'eau : 512 points de 0 à 3000 Hz
WF_FFT = 8192
WF_RATE_S = 0.25

# Fréquences FT8 (Hz) : (nom, fréquence, émission possible en HB3)
FT8_FREQS = [
    ("160m", 1_840_000), ("80m", 3_573_000), ("40m", 7_074_000), ("30m", 10_136_000),
    ("20m", 14_074_000), ("17m", 18_100_000), ("15m", 21_074_000), ("12m", 24_915_000),
    ("10m", 28_074_000), ("6m", 50_313_000), ("2m", 144_174_000),
]


# ---------------------------------------------------------------------------
# Horloge
# ---------------------------------------------------------------------------
def sntp_query(server: str, timeout: float = 2.0) -> tuple[float, float]:
    """Interroge un serveur NTP. Renvoie (décalage en s à ajouter à time.time(), délai aller-retour)."""
    packet = b"\x1b" + 47 * b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t1 = time.time()
        s.sendto(packet, (server, 123))
        data, _ = s.recvfrom(512)
        t4 = time.time()
    if len(data) < 48:
        raise ValueError("réponse NTP trop courte")

    def ts(offset):
        sec, frac = struct.unpack("!II", data[offset:offset + 8])
        return sec - NTP_EPOCH + frac / 2 ** 32

    t2, t3 = ts(32), ts(40)
    if t3 <= 0:
        raise ValueError("horodatage NTP invalide")
    return ((t2 - t1) + (t3 - t4)) / 2.0, (t4 - t1) - (t3 - t2)


class Clock:
    def __init__(self):
        self.ntp_offset = 0.0
        self.ntp_ok = False
        self.ntp_server = ""
        self.last_sync = 0.0
        self.dt_corr = 0.0
        self._dts: deque = deque(maxlen=300)
        self._lock = threading.Lock()

    def now(self) -> float:
        return time.time() + self.ntp_offset + self.dt_corr

    def sync_ntp(self) -> bool:
        for server in NTP_SERVERS:
            try:
                offset, delay = sntp_query(server)
            except Exception as e:
                log.debug("NTP %s : %s", server, e)
                continue
            with self._lock:
                self.ntp_offset, self.ntp_ok, self.ntp_server = offset, True, server
                self.last_sync = time.time()
            log.info("Horloge NTP (%s) : écart PC %+.3f s (aller-retour %.0f ms)", server, offset, delay * 1000)
            return True
        self.ntp_ok = False
        log.warning("Horloge : aucun serveur NTP joignable, recalage sur les stations reçues uniquement")
        return False

    def add_dts(self, dts):
        """Recalage fin : si les stations arrivent toutes en avance ou en retard, c'est notre horloge."""
        with self._lock:
            self._dts.extend(dts)
            if len(self._dts) < 12:
                return
            med = statistics.median(self._dts)
            self._dts.clear()
            if abs(med) >= DT_ADJUST_MIN:
                # DT positif = signaux en retard sur notre tranche = notre horloge avance
                self.dt_corr = max(-DT_CORR_MAX, min(DT_CORR_MAX, self.dt_corr - 0.6 * med))
                log.info("Horloge : DT médian %+.2f s, correction totale %+.2f s", med, self.dt_corr)

    def total_offset(self) -> float:
        return self.ntp_offset + self.dt_corr


# ---------------------------------------------------------------------------
# Locator, distance, analyse des messages
# ---------------------------------------------------------------------------
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}([A-X]{2})?$")
CALL_RE = re.compile(r"^(?=.*[0-9])(?=.*[A-Z])[A-Z0-9/]{3,12}$")
CQ_WORDS = {"DX", "POTA", "SOTA", "WWFF", "TEST", "NA", "EU", "AS", "AF", "OC", "SA", "FD", "RU", "WW"}


def grid_to_latlon(grid: str):
    g = grid.upper()
    if not GRID_RE.match(g):
        return None
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6:
        lon += (ord(g[4]) - 65) * (2 / 24) + 1 / 24
        lat += (ord(g[5]) - 65) * (1 / 24) + 0.5 / 24
    else:
        lon += 1.0
        lat += 0.5
    return lat, lon


def distance_bearing(g1: str, g2: str):
    a, b = grid_to_latlon(g1), grid_to_latlon(g2)
    if not a or not b:
        return None, None
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    d = 2 * 6371 * math.asin(math.sqrt(math.sin((la2 - la1) / 2) ** 2
                                       + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))
    y = math.sin(lo2 - lo1) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1)
    return round(d), round((math.degrees(math.atan2(y, x)) + 360) % 360)


def clean_call(tok: str) -> str:
    return tok.strip("<>").upper()


def is_grid(tok: str) -> bool:
    return bool(GRID_RE.match(tok)) and tok != "RR73"


def parse_message(msg: str) -> dict:
    """Retourne {sender, to, grid, is_cq, cq_tag, report}. sender = station qui émet ce message."""
    toks = msg.upper().split()
    out = {"sender": "", "to": "", "grid": "", "is_cq": False, "cq_tag": "", "report": ""}
    if not toks:
        return out
    if toks[0] in ("CQ", "QRZ"):
        out["is_cq"] = True
        rest = toks[1:]
        if rest and is_grid(rest[-1]):
            out["grid"] = rest[-1]
            rest = rest[:-1]
        if len(rest) >= 2 and (rest[0] in CQ_WORDS or (len(rest[0]) <= 4 and not CALL_RE.match(clean_call(rest[0])))):
            out["cq_tag"] = rest[0]
            rest = rest[1:]
        if rest:
            out["sender"] = clean_call(rest[-1])
        out["to"] = "CQ"
        return out
    if len(toks) >= 2:
        out["to"], out["sender"] = clean_call(toks[0]), clean_call(toks[1])
        extra = toks[2:]
        if extra:
            if is_grid(extra[0]):
                out["grid"] = extra[0]
            else:
                out["report"] = extra[0]
    return out


# ---------------------------------------------------------------------------
# Traitement audio
# ---------------------------------------------------------------------------
def _lowpass_taps(cutoff_hz: float, fs: float, n: int = 101) -> np.ndarray:
    m = np.arange(n) - (n - 1) / 2
    fc = cutoff_hz / fs
    h = 2 * fc * np.sinc(2 * fc * m) * np.hamming(n)
    return (h / h.sum()).astype(np.float32)


_LP = _lowpass_taps(4800.0, FS_IN)


def decimate_48k_to_12k(x: np.ndarray) -> np.ndarray:
    y = np.convolve(x.astype(np.float32), _LP, mode="same")
    return y[::4]


# ---------------------------------------------------------------------------
# Décodeurs
# ---------------------------------------------------------------------------
JT9_LINE_RE = re.compile(r"^\s*(\d{4,6})\s+(-?\d+)\s+(-?\d+\.\d+)\s+(\d+)\s+[~+#:*`]\s+(.+?)\s*$")


def find_jt9(user_path: str = "") -> str:
    """Chemin de jt9.exe : celui donné dans les réglages, sinon recherche dans les dossiers habituels."""
    if user_path:
        p = Path(user_path)
        if p.is_dir():
            p = p / ("jt9.exe" if os.name == "nt" else "jt9")
        return str(p) if p.is_file() else ""
    candidates = []
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates += [Path(base) / "wsjtx" / "bin" / "jt9.exe", Path(base) / "WSJT-X" / "bin" / "jt9.exe",
                           Path(base) / "Programs" / "wsjtx" / "bin" / "jt9.exe"]
    candidates += [Path("C:/WSJT/wsjtx/bin/jt9.exe"), Path("C:/WSJT-X/bin/jt9.exe"),
                   Path("/usr/bin/jt9"), Path("/usr/local/bin/jt9")]
    for c in candidates:
        if c.is_file():
            return str(c)
    found = shutil.which("jt9")
    return found or ""


def parse_jt9_output(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        m = JT9_LINE_RE.match(line)
        if not m:
            continue
        msg = re.sub(r"\s+a\d\s*$", "", m.group(5)).strip()   # « a1 », « a2 » = décodage assisté
        out.append({"snr": int(m.group(2)), "dt": float(m.group(3)), "freq": int(m.group(4)), "msg": msg})
    return out


_install = {"running": False, "done": False, "msg": ""}


def ensure_ft8lib() -> tuple[bool, str]:
    """Importe ft8lib ; s'il manque, l'installe automatiquement avec pip (une seule tentative)."""
    try:
        import ft8lib  # noqa: F401
        return True, "ok"
    except ImportError:
        pass
    if getattr(sys, "frozen", False):        # version .exe : ft8lib est intégré, pas de pip possible
        return False, "ft8lib absent de cette version : utilisez le moteur WSJT-X (jt9)"
    if _install["running"]:
        return False, "Installation de ft8lib en cours…"
    if _install["done"]:
        return False, _install["msg"]
    _install["running"] = True
    log.info("ft8lib absent : installation automatique (pip install ft8lib)…")
    try:
        flags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "ft8lib"],
                              capture_output=True, text=True, timeout=300, creationflags=flags)
        importlib.invalidate_caches()
        import ft8lib  # noqa: F401
        _install["msg"] = "ft8lib installé automatiquement"
        log.info(_install["msg"])
        return True, _install["msg"]
    except Exception as e:
        tail = ""
        if "proc" in locals():
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
            tail = tail[0]
        _install["msg"] = f"Installation automatique de ft8lib impossible ({tail or e}) : lancez « pip install ft8lib »"
        log.warning(_install["msg"])
        return False, _install["msg"]
    finally:
        _install["running"] = False
        _install["done"] = True


def decode_with_ft8lib(audio12k: np.ndarray) -> list[dict]:
    import ft8lib  # pip install ft8lib
    res = ft8lib.decode_ft8(np.asarray(audio12k, dtype=np.float64))
    out = []
    for d in res or []:
        out.append({"snr": int(round(float(d.snr))), "dt": round(float(d.dt), 2),
                    "freq": int(round(float(d.freq))), "msg": str(d.message).strip()})
    return out


def decode_with_jt9(audio12k: np.ndarray, jt9_path: str, slot_start: float) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="ftx1_ft8_") as tmp:
        name = time.strftime("%y%m%d_%H%M%S", time.gmtime(slot_start)) + ".wav"
        wav_path = os.path.join(tmp, name)
        pcm = np.clip(audio12k / (np.max(np.abs(audio12k)) + 1e-9) * 20000, -32767, 32767).astype(np.int16)
        with wave.open(wav_path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(FS_DEC)
            w.writeframes(pcm.tobytes())
        flags = 0x08000000 if os.name == "nt" else 0          # CREATE_NO_WINDOW
        proc = subprocess.run([jt9_path, "-8", "-d", "3", "-a", tmp, "-t", tmp, wav_path],
                              cwd=tmp, capture_output=True, text=True, timeout=13, creationflags=flags)
        text = proc.stdout
        decoded = os.path.join(tmp, "decoded.txt")
        if not parse_jt9_output(text) and os.path.exists(decoded):
            text = Path(decoded).read_text(errors="ignore")
        return parse_jt9_output(text)


# ---------------------------------------------------------------------------
# PSK Reporter (protocole IPFIX sur UDP, voir pskreporter.info/pskdev.html)
# ---------------------------------------------------------------------------
PSK_HOST, PSK_PORT = "report.pskreporter.info", 4739
PSK_SOFTWARE = "LOCAL REMOTE FTX-1"
PSK_INTERVAL_S = 300
PSK_MAX_PACKET = 1400

# Modèle « récepteur » : indicatif, locator, logiciel
_RX_TEMPLATE = bytes.fromhex(
    "00030024 99920003 0001"
    "8002FFFF 0000768F"
    "8004FFFF 0000768F"
    "8008FFFF 0000768F"
    "0000".replace(" ", ""))
# Modèle « émetteur » : indicatif, fréquence, SNR, mode, locator, source (1 = automatique), heure
_TX_TEMPLATE = bytes.fromhex(
    "0002003C 99930007"
    "8001FFFF 0000768F"
    "80050004 0000768F"
    "80060001 0000768F"
    "800AFFFF 0000768F"
    "8003FFFF 0000768F"
    "800B0001 0000768F"
    "00960004".replace(" ", ""))


def _ipfix_str(s: str) -> bytes:
    b = s.encode("ascii", errors="ignore")[:254]
    return bytes([len(b)]) + b


def _pad4(b: bytes) -> bytes:
    return b + b"\0" * (-len(b) % 4)


def build_psk_packets(spots: list[dict], my_call: str, my_grid: str, seq: int, session_id: int,
                      with_templates: bool, now: float | None = None) -> list[bytes]:
    """Construit un ou plusieurs datagrammes PSK Reporter (≤ 1400 octets chacun)."""
    now = int(now if now is not None else time.time())
    rx_body = _ipfix_str(my_call) + _ipfix_str(my_grid) + _ipfix_str(PSK_SOFTWARE)
    rx_set = _pad4(b"\x99\x92" + struct.pack("!H", len(_pad4(rx_body)) + 4) + rx_body)
    head_extra = (_RX_TEMPLATE + _TX_TEMPLATE if with_templates else b"") + rx_set
    packets, records = [], []

    def flush():
        nonlocal seq
        body = b"".join(records)
        tx_set = _pad4(b"\x99\x93" + struct.pack("!H", len(_pad4(body)) + 4) + body) if records else b""
        payload = head_extra + tx_set
        header = struct.pack("!HHIII", 0x000A, 16 + len(payload), now, seq, session_id)
        packets.append(header + payload)
        seq += len(records)
        records.clear()

    for sp in spots:
        rec = (_ipfix_str(sp["call"]) + struct.pack("!I", int(sp["freq"])) + struct.pack("!b", max(-128, min(127, int(sp["snr"]))))
               + _ipfix_str(sp.get("mode", "FT8")) + _ipfix_str(sp.get("grid", "")) + b"\x01"
               + struct.pack("!I", int(sp["time"])))
        if records and 16 + len(head_extra) + 4 + sum(map(len, records)) + len(rec) + 4 > PSK_MAX_PACKET:
            flush()
        records.append(rec)
    if records:
        flush()
    return packets


class PskReporter:
    def __init__(self, settings: dict):
        self.settings = settings
        self.session_id = int.from_bytes(os.urandom(4), "big")
        self.seq = 0
        self.packets_sent = 0
        self.spots_sent = 0
        self.pending: dict[str, dict] = {}
        self.last_reported: dict[str, tuple[float, int]] = {}   # indicatif -> (heure, bande)
        self.next_send = time.monotonic() + 60 + (os.urandom(1)[0] % 30)
        self.last_templates = 0.0
        self.status = ""
        self._sock = None
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True, name="pskreporter").start()

    def enabled(self) -> bool:
        call = self.settings.get("my_call", "")
        return bool(self.settings.get("psk_report", True)) and bool(CALL_RE.match(call.upper()))

    def add(self, call: str, dial_hz: int | None, audio_hz: int, snr: int, grid: str, t: float, mode: str = "FT8"):
        if not self.enabled() or not dial_hz or call.upper() == self.settings.get("my_call", "").upper():
            return
        freq = int(dial_hz) + int(audio_hz)
        band = int(dial_hz // 1_000_000)
        with self._lock:
            last = self.last_reported.get(call)
            if last and last[1] == band and t - last[0] < 3600:
                return                       # déjà signalé sur cette bande depuis moins d'une heure
            self.pending[call] = {"call": call, "freq": freq, "snr": snr, "grid": grid, "time": t, "mode": mode,
                                  "band": band}

    def _loop(self):
        while True:
            time.sleep(5)
            if time.monotonic() < self.next_send:
                continue
            self.next_send = time.monotonic() + PSK_INTERVAL_S + (os.urandom(1)[0] % 30)
            if self.enabled():
                self.flush()

    def flush(self):
        with self._lock:
            spots = list(self.pending.values())
            self.pending.clear()
        if not spots:
            return
        with_templates = self.packets_sent < 3 or time.time() - self.last_templates > 3600
        packets = build_psk_packets(spots, self.settings.get("my_call", "").upper(),
                                    self.settings.get("my_grid", "").upper(), self.seq, self.session_id, with_templates)
        try:
            if self._sock is None:
                self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # même port source à chaque envoi
            for p in packets:
                self._sock.sendto(p, (PSK_HOST, PSK_PORT))
                self.packets_sent += 1
        except Exception as e:
            self.status = f"PSK Reporter : envoi impossible ({e})"
            log.warning(self.status)
            return
        if with_templates:
            self.last_templates = time.time()
        self.seq += len(spots)
        self.spots_sent += len(spots)
        with self._lock:
            for sp in spots:
                self.last_reported[sp["call"]] = (sp["time"], sp["band"])
        self.status = f"PSK Reporter : {len(spots)} station(s) envoyée(s) à {time.strftime('%H:%M', time.gmtime())} UTC"
        log.info(self.status)

    def snapshot(self) -> dict:
        return {"enabled": self.enabled(), "status": self.status, "pending": len(self.pending),
                "sent": self.spots_sent,
                "next_s": max(0, int(self.next_send - time.monotonic()))}


# ---------------------------------------------------------------------------
# Récepteur
# ---------------------------------------------------------------------------
class Ft8Receiver:
    RING_S = 32

    def __init__(self, clock: Clock, settings: dict):
        self.clock = clock
        self.settings = settings            # dict partagé : engine, jt9_path, my_call, my_grid
        self.enabled = False
        self.device: int | None = None
        self.stream = None
        self.capture = None             # CaptureHub fourni par le serveur
        self.last_cb = 0.0
        self.zero_since = 0.0
        self._ring = np.zeros(FS_IN * self.RING_S, dtype=np.float32)
        self._written = 0
        self._last_t = 0.0
        self._lock = threading.Lock()
        self._last_slot_done = 0.0
        self.stations: dict[str, dict] = {}
        self.decodes: deque = deque(maxlen=150)
        self.version = 0
        self.status = "Arrêté"
        self.engine_msg = ""
        self.last_count = 0
        self.last_decode_ms = 0
        self.level_db = -99.0
        self.paused_by_tx = lambda: False   # remplacé par le serveur (ptt.active)
        self.dial_freq = lambda: None       # remplacé par le serveur (fréquence du poste)
        self.psk = PskReporter(settings)
        self.on_decoded = lambda entries, slot_start: None   # remplacé par le serveur (séquenceur QSO)
        self.worked_info = lambda call: None                  # remplacé par le serveur (journal)
        self.wf_rows: deque = deque(maxlen=24)
        threading.Thread(target=self._worker, daemon=True, name="ft8-rx").start()
        threading.Thread(target=self._wf_worker, daemon=True, name="ft8-wf").start()

    # --- moteur ---------------------------------------------------------
    def engine_check(self) -> tuple[bool, str]:
        engine = self.settings.get("engine", "ft8lib")
        if engine == "jt9":
            path = find_jt9(self.settings.get("jt9_path", ""))
            if not path:
                return False, "jt9.exe introuvable : indiquez le chemin de WSJT-X dans Réglages"
            return True, f"WSJT-X jt9 : {path}"
        try:
            import ft8lib
            return True, f"ft8lib {getattr(ft8lib, '__version__', '')}".strip()
        except ImportError:
            if _install["running"]:
                return False, "Installation de ft8lib en cours…"
            return False, _install["msg"] or "Paquet ft8lib absent : installation automatique au démarrage du FT8"

    # --- capture audio --------------------------------------------------
    def start(self, device: int):
        import sounddevice as sd
        self.stop_stream()
        dev = sd.query_devices(device)
        channels = 2 if dev["max_input_channels"] >= 2 else 1

        def callback(indata, frames, time_info, status):
            block = indata[:, 0].astype(np.float32)
            now_m = time.monotonic()
            self.last_cb = now_m
            if self.paused_by_tx():
                block = np.zeros_like(block)            # pas de décodage de notre propre émission
                self.zero_since = 0.0
            elif not block.any():
                if not self.zero_since:
                    self.zero_since = now_m             # silence numérique parfait = carte son morte ?
            else:
                self.zero_since = 0.0
            self.feed(block, latency_s=self.stream.latency if self.stream else 0.0)

        self.last_cb = 0.0
        self.zero_since = 0.0
        if self.capture is not None:            # capture partagée du serveur (Linux : obligatoire)
            self.stream = self.capture.open_input(device, callback)
        else:
            self.stream = sd.InputStream(device=device, samplerate=FS_IN, channels=channels, dtype="int16",
                                         blocksize=960, latency="high", callback=callback)
        self.stream.start()
        self.device = device

    def stop_stream(self):
        self.last_cb = 0.0
        self.zero_since = 0.0
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.stream = None

    def feed(self, block: np.ndarray, latency_s: float = 0.0, t_end: float | None = None):
        """Ajoute un bloc audio 48 kHz. t_end = heure (horloge corrigée) du dernier échantillon."""
        n = len(block)
        t = (self.clock.now() - latency_s) if t_end is None else t_end
        with self._lock:
            pos = self._written % len(self._ring)
            first = min(n, len(self._ring) - pos)
            self._ring[pos:pos + first] = block[:first]
            if first < n:
                self._ring[:n - first] = block[first:]
            self._written += n
            self._last_t = t
        rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2))) + 1e-9
        self.level_db = round(20 * math.log10(rms / 32768.0), 1)

    def extract(self, t0: float, t1: float) -> np.ndarray | None:
        with self._lock:
            end_idx = self._written - int(round((self._last_t - t1) * FS_IN))
            if self._written < end_idx <= self._written + 480:     # < 10 ms d'avance : arrondi d'horloge
                end_idx = self._written
            start_idx = end_idx - int(round((t1 - t0) * FS_IN))
            if start_idx < max(0, self._written - len(self._ring)) or end_idx > self._written:
                return None
            idx = np.arange(start_idx, end_idx) % len(self._ring)
            return self._ring[idx].copy()

    # --- boucle de décodage --------------------------------------------
    def _worker(self):
        while True:
            time.sleep(0.05)
            if not self.enabled or self._written == 0:
                continue
            now = self.clock.now()
            slot = math.floor(now / SLOT_S) * SLOT_S
            target = slot if now >= slot + DECODE_AT_S else slot - SLOT_S
            if target <= self._last_slot_done:
                continue
            audio = self.extract(target, target + DECODE_AT_S)
            if audio is None:
                if now > target + SLOT_S + 1.5:             # tranche perdue (démarrage, coupure audio)
                    self._last_slot_done = target
                    self.status = "En attente d'une tranche complète…"
                continue
            self._last_slot_done = target
            audio = np.concatenate((audio, np.zeros(int((SLOT_S - DECODE_AT_S) * FS_IN), dtype=np.float32)))
            self._decode_slot(audio, target)

    def _wf_worker(self):
        win = np.hanning(WF_FFT).astype(np.float32)
        floor = None
        while True:
            time.sleep(WF_RATE_S)
            if not self.enabled or self._written < WF_FFT:
                continue
            with self._lock:
                idx = np.arange(self._written - WF_FFT, self._written) % len(self._ring)
                x = self._ring[idx].copy()
            spec = np.abs(np.fft.rfft(x * win))[:WF_BINS]
            db = 20 * np.log10(spec + 1e-3)
            if not np.any(x):
                self.wf_rows.append(bytes(WF_BINS))
                continue
            f = float(np.percentile(db, 25))
            floor = f if floor is None else floor * 0.9 + f * 0.1
            row = np.clip((db - floor + 6) * (255 / 36), 0, 255).astype(np.uint8)
            self.wf_rows.append(row.tobytes())

    def _decode_slot(self, audio48k: np.ndarray, slot_start: float):
        ok, msg = self.engine_check()
        self.engine_msg = msg
        if not ok:
            self.status = msg
            return
        t0 = time.monotonic()
        audio12k = decimate_48k_to_12k(audio48k)
        try:
            if self.settings.get("engine") == "jt9":
                results = decode_with_jt9(audio12k, find_jt9(self.settings.get("jt9_path", "")), slot_start)
            else:
                results = decode_with_ft8lib(audio12k)
        except Exception as e:
            self.status = f"Erreur du décodeur : {e}"
            log.warning("FT8 : %s", e)
            return
        self.last_decode_ms = int((time.monotonic() - t0) * 1000)
        self.ingest(results, slot_start)

    def ingest(self, results: list[dict], slot_start: float):
        my_call = self.settings.get("my_call", "").upper()
        my_grid = self.settings.get("my_grid", "")
        hhmmss = time.strftime("%H%M%S", time.gmtime(slot_start))
        entries = []
        for r in results:
            p = parse_message(r["msg"])
            entry = {**r, "time": hhmmss, "slot": slot_start, **p,
                     "to_me": bool(my_call) and p["to"] == my_call}
            self.decodes.append(entry)
            entries.append(entry)
            call = p["sender"]
            if not call or not CALL_RE.match(call):
                continue
            st = self.stations.get(call, {"call": call, "grid": "", "km": None, "az": None, "count": 0, "hist": []})
            if p["grid"]:
                st["grid"] = p["grid"]
                st["km"], st["az"] = distance_bearing(my_grid, p["grid"]) if my_grid else (None, None)
            st.update(snr=r["snr"], dt=r["dt"], freq=r["freq"], msg=r["msg"], last=slot_start,
                      is_cq=p["is_cq"], cq_tag=p["cq_tag"], to=p["to"], to_me=entry["to_me"])
            st["count"] += 1
            hist = [h for h in st.get("hist", []) if h[0] != slot_start][-5:]
            st["hist"] = hist + [(slot_start, r["snr"])]
            self.stations[call] = st
            self.psk.add(call, self.dial_freq(), r["freq"], r["snr"], st["grid"], slot_start)
        expire = slot_start - STATION_TTL_S
        for call in [c for c, s in self.stations.items() if s["last"] < expire]:
            del self.stations[call]
        if results:
            self.clock.add_dts([r["dt"] for r in results if abs(r["dt"]) < 2.5])
        self.last_count = len(results)
        self.status = f"{len(results)} décodage(s) à {hhmmss[:2]}:{hhmmss[2:4]}:{hhmmss[4:]} UTC"
        self.version += 1
        try:
            self.on_decoded(entries, slot_start)
        except Exception as e:
            log.exception("FT8 séquenceur : %s", e)

    def add_tx_line(self, msg: str, slot_start: float, freq: int):
        """Nos propres émissions apparaissent dans les messages bruts (en rouge)."""
        p = parse_message(msg)
        self.decodes.append({"snr": 0, "dt": 0.0, "freq": freq, "msg": msg, "tx": True,
                             "time": time.strftime("%H%M%S", time.gmtime(slot_start)), "slot": slot_start,
                             **p, "to_me": False})
        self.version += 1

    # --- état pour la page ---------------------------------------------
    def station_list(self) -> list[dict]:
        now = self.clock.now()
        rows = []
        for s in self.stations.values():
            row = {k: s.get(k) for k in ("call", "snr", "dt", "freq", "grid", "km", "az", "msg",
                                         "is_cq", "cq_tag", "to", "to_me", "count")}
            row["age"] = max(0, int(now - s["last"] - SLOT_S))
            row["parity"] = int(round(s["last"] / SLOT_S)) % 2
            hist = s.get("hist", [])
            row["hist"] = [h[1] if s["last"] - h[0] < 6 * SLOT_S + 1 else None for h in hist]
            w = self.worked_info(s["call"])
            row["worked"] = w
            rows.append(row)
        # m'appellent, puis CQ récents jamais contactés, puis CQ déjà contactés, puis le reste
        def rank(r):
            w = r["worked"] or {}
            need = 0 if not w else (1 if not w.get("this_band") else 2)
            fresh = r["age"] < 16
            return (not r["to_me"], not (r["is_cq"] and fresh), need, r["age"] // 15, -r["snr"])
        rows.sort(key=rank)
        return rows[:80]

    def snapshot(self, full: bool) -> dict:
        now = self.clock.now()
        snap = {
            "enabled": self.enabled,
            "status": self.status,
            "engine": self.settings.get("engine", "ft8lib"),
            "engine_msg": self.engine_msg or self.engine_check()[1],
            "jt9_path": self.settings.get("jt9_path", ""),
            "my_call": self.settings.get("my_call", ""),
            "my_grid": self.settings.get("my_grid", ""),
            "clock_offset": round(self.clock.total_offset(), 3),
            "ntp_ok": self.clock.ntp_ok,
            "ntp_server": self.clock.ntp_server,
            "dt_corr": round(self.clock.dt_corr, 2),
            "slot_left": round(SLOT_S - (now % SLOT_S), 1),
            "utc": time.strftime("%H:%M:%S", time.gmtime(now)),
            "level_db": self.level_db,
            "last_count": self.last_count,
            "decode_ms": self.last_decode_ms,
            "version": self.version,
            "device": self.device,
            "psk": self.psk.snapshot(),
            "psk_report": bool(self.settings.get("psk_report", True)),
        }
        if full:
            snap["stations"] = self.station_list()
            snap["decodes"] = list(self.decodes)[-60:]
        return snap
