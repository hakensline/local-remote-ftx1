"""Petites fonctions propres au système (Windows / Linux), partagées par server.py et verifier.py."""
import os
from pathlib import Path

IS_WINDOWS = os.name == "nt"


def prepare_audio_env() -> None:
    """Linux : à appeler AVANT « import sounddevice ».
    Les versions récentes de PortAudio essaient de joindre le serveur de son du bureau
    (PipeWire / PulseAudio) et échouent complètement s'il est introuvable — c'est le cas
    d'un service système, lancé hors de la session. On lui indique où il se trouve."""
    if IS_WINDOWS:
        return
    run = f"/run/user/{os.getuid()}"
    if not os.environ.get("XDG_RUNTIME_DIR") and os.path.isdir(run):
        os.environ["XDG_RUNTIME_DIR"] = run
    sock = os.path.join(os.environ.get("XDG_RUNTIME_DIR", run), "pulse", "native")
    if not os.environ.get("PULSE_SERVER") and os.path.exists(sock):
        os.environ["PULSE_SERVER"] = f"unix:{sock}"


def _cat_candidates(by_id: Path) -> list[str]:
    """Ports possibles du FTX-1, du plus probable au moins probable.
    Le CAT est sur le pont Silicon Labs CP2105, interface 0 (« if00 »). Le FTX-1 présente aussi
    un périphérique « YAESU HRI USB I/F » qui ne répond PAS aux commandes CAT : en dernier."""
    try:
        names = sorted(p.name for p in by_id.iterdir()) if by_id.is_dir() else []
    except OSError:
        names = []
    order = []
    for test in (lambda n: ("cp210" in n or "silicon_labs" in n) and "if00" in n,
                 lambda n: ("cp210" in n or "silicon_labs" in n),
                 lambda n: "if00" in n and "yaesu" not in n,
                 lambda n: "yaesu" in n):
        for n in names:
            if test(n.lower()) and str(by_id / n) not in order:
                order.append(str(by_id / n))
    for dev in ("/dev/ttyUSB0", "/dev/ttyUSB1", "/dev/ttyACM0"):
        if Path(dev).exists() and dev not in order:
            order.append(dev)
    return order


def _answers_cat(port: str, baud: int) -> bool:
    try:
        import serial
        with serial.Serial(port, baud, timeout=0.6) as s:
            s.reset_input_buffer()
            s.write(b"FA;")
            return s.read(16).startswith(b"FA")
    except Exception:
        return False


def detect_cat_port(by_id_dir: str = "/dev/serial/by-id", windows: bool | None = None,
                    baud: int = 38400, probe: bool = True) -> str:
    """Port CAT par défaut : COM5 sous Windows ; sous Linux, le port où le FTX-1 répond à « FA; »
    (essai des ports du poste dans l'ordre le plus probable), sinon le plus probable."""
    if IS_WINDOWS if windows is None else windows:
        return "COM5"
    cands = _cat_candidates(Path(by_id_dir))
    if probe:
        for c in cands:
            if _answers_cat(c, baud):
                return c
    return cands[0] if cands else "/dev/ttyUSB0"
