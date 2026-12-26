"""
Séquenceur de QSO FT8 pour LOCAL REMOTE FTX-1 (logique inspirée de Costas / WSJT-X)

- Appel d'une station en un clic, réponse à une station qui vous appelle, appel CQ
- Enchaînement automatique : locator -> rapport -> R-rapport -> RR73 -> 73
- Bande de 5 cases (fait / en émission / attendu / à venir), essais max, abandon
- Auto-call : appelle tout seul la meilleure station en CQ
- Chien de garde : rien de nouveau ne part après N min sans action de l'opérateur (réglable 1 à 60 min)
- Journal ADIF (ft8_log.adi) + « déjà contacté » par bande
"""
import math
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ft8_engine import CALL_RE, GRID_RE, SLOT_S, distance_bearing, parse_message
import ft8_tx

WATCHDOG_DEFAULT_MIN = 6
WATCHDOG_MAX_MIN = 60
CALLER_TTL_S = 120
REPORT_RE_CHARS = "+-"

BANDS = [("160m", 1_800_000, 2_000_000), ("80m", 3_500_000, 4_000_000), ("60m", 5_300_000, 5_410_000),
         ("40m", 7_000_000, 7_300_000), ("30m", 10_100_000, 10_150_000), ("20m", 14_000_000, 14_350_000),
         ("17m", 18_068_000, 18_168_000), ("15m", 21_000_000, 21_450_000), ("12m", 24_890_000, 24_990_000),
         ("11m", 26_500_000, 28_000_000), ("10m", 28_000_000, 29_700_000), ("6m", 50_000_000, 54_000_000),
         ("2m", 144_000_000, 148_000_000), ("70cm", 420_000_000, 450_000_000)]


def band_of(freq: int | None) -> str:
    if not freq:
        return ""
    for name, lo, hi in BANDS:
        if lo <= freq < hi:
            return name
    return ""


def slot_parity(slot_start: float) -> int:
    return int(round(slot_start / SLOT_S)) % 2


def fmt_report(snr: int | None) -> str:
    v = max(-30, min(30, int(snr if snr is not None else -10)))
    return f"{v:+03d}"


def classify(extra: str) -> tuple[str, str]:
    """('grid'|'rpt'|'rrpt'|'rrr'|'rr73'|'73'|'', valeur)"""
    e = extra.upper()
    if not e:
        return "", ""
    if e == "RR73":
        return "rr73", e
    if e == "RRR":
        return "rrr", e
    if e == "73":
        return "73", e
    if e.startswith("R") and len(e) >= 3 and e[1] in REPORT_RE_CHARS and e[2:].isdigit():
        return "rrpt", e[1:]
    if e[0] in REPORT_RE_CHARS and e[1:].isdigit():
        return "rpt", e
    if GRID_RE.match(e):
        return "grid", e
    return "", e


# ---------------------------------------------------------------------------
# Journal ADIF
# ---------------------------------------------------------------------------
_ADIF_TAG = re.compile(r"<(\w+)(?::(\d+))?(?::\w)?>", re.I)


def parse_adif(text: str) -> list[dict]:
    """Lecture ADIF respectant la longueur annoncée de chaque champ."""
    m = re.search(r"<EOH>", text, re.I)
    pos = m.end() if m else 0
    recs, cur = [], {}
    while True:
        t = _ADIF_TAG.search(text, pos)
        if not t:
            break
        name = t.group(1).upper()
        if name == "EOR":
            if cur:
                recs.append(cur)
            cur = {}
            pos = t.end()
            continue
        n = int(t.group(2) or 0)
        cur[name] = text[t.end():t.end() + n]
        pos = t.end() + n
    return recs


def _adif_field(name: str, value) -> str:
    v = str(value)
    return f"<{name}:{len(v)}>{v} "


class AdifLog:
    def __init__(self, path: Path):
        self.path = path
        self.worked: dict[str, dict] = {}          # call -> {"bands": set, "last": "AAAA-MM-JJ", "last_band": ""}
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            text = self.path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return
        for rec in parse_adif(text):
            call = rec.get("CALL", "").strip().upper()
            if call:
                self._remember(call, rec.get("BAND", "").strip().lower(), rec.get("QSO_DATE", "").strip())

    def _remember(self, call: str, band: str, date: str):
        w = self.worked.setdefault(call, {"bands": set(), "last": "", "last_band": ""})
        if band:
            w["bands"].add(band)
        d = f"{date[:4]}-{date[4:6]}-{date[6:8]}" if len(date) >= 8 else date
        if d >= w["last"]:
            w["last"], w["last_band"] = d, band

    def add(self, q: dict) -> str:
        t_on = datetime.fromtimestamp(q["t_on"], timezone.utc)
        t_off = datetime.fromtimestamp(q["t_off"], timezone.utc)
        rec = "".join([
            _adif_field("CALL", q["call"]),
            _adif_field("GRIDSQUARE", q["grid"]) if q.get("grid") else "",
            _adif_field("MODE", "FT8"),
            _adif_field("RST_SENT", q["rst_sent"]),
            _adif_field("RST_RCVD", q["rst_rcvd"]),
            _adif_field("QSO_DATE", t_on.strftime("%Y%m%d")),
            _adif_field("TIME_ON", t_on.strftime("%H%M%S")),
            _adif_field("QSO_DATE_OFF", t_off.strftime("%Y%m%d")),
            _adif_field("TIME_OFF", t_off.strftime("%H%M%S")),
            _adif_field("BAND", q["band"]) if q.get("band") else "",
            _adif_field("FREQ", f"{q['freq_hz'] / 1e6:.6f}") if q.get("freq_hz") else "",
            _adif_field("STATION_CALLSIGN", q["my_call"]),
            _adif_field("MY_GRIDSQUARE", q["my_grid"]),
            _adif_field("TX_PWR", q["power"]) if q.get("power") else "",
            _adif_field("COMMENT", "LOCAL REMOTE FTX-1"),
        ]) + "<EOR>\n"
        with self._lock:
            new = not self.path.exists()
            with open(self.path, "a", encoding="utf-8") as f:
                if new:
                    f.write("LOCAL REMOTE FTX-1 — journal FT8\n" + _adif_field("ADIF_VER", "3.1.4")
                            + _adif_field("PROGRAMID", "LOCAL-REMOTE-FTX1") + "<EOH>\n")
                f.write(rec)
            self._remember(q["call"], q.get("band", ""), t_on.strftime("%Y%m%d"))
        return rec


# ---------------------------------------------------------------------------
# Opérateur FT8
# ---------------------------------------------------------------------------
class Ft8Operator:
    def __init__(self, settings: dict, clock, receiver, log_path: Path):
        self.s = settings              # my_call, my_grid, tx_offset, tx_offset_auto, tx_level, max_tries, auto_log
        self.clock = clock
        self.rx = receiver
        self.log = AdifLog(log_path)
        self.lock = threading.RLock()
        self.dial_freq = lambda: None
        self.power = lambda: None
        self.callers: dict[str, dict] = {}
        self.session: list[dict] = []
        self.last_touch = time.monotonic()
        self.watchdog_msg = ""
        self.cq_running = False
        self.auto_call = False
        self.cq_count = 0
        self.on_air: dict | None = None
        self.notice = ""
        self.notice_until = 0.0
        self.version = 0
        self._audio_cache: tuple[str, int, object] | None = None
        self._recent_fail: set = set()
        self.auto_t0 = 0.0            # début de la session automatique (CQ ou auto-call)
        self.auto_qsos = 0            # QSO loggés pendant cette session
        self.auto_stop_msg = ""
        self._reset_qso()

    # --- état d'un QSO -------------------------------------------------
    def _reset_qso(self):
        self.partner = ""
        self.p_grid = ""
        self.p_snr = None
        self.role = ""                 # "caller" (j'appelle) | "cq" (on répond à mon CQ)
        self.stage = -1                # index de la prochaine case à envoyer (0, 2, 4) / -1 = rien
        self.caption = "Pas en contact"
        self.rpt_sent = ""
        self.rpt_rcvd = ""
        self.tx_parity: int | None = None
        self.tries = 0
        self.last_sent = ""
        self.logged = False
        self.halted = False
        self.t_on = 0.0
        self.boxes: list[dict] = []
        self.finish_after_tx = False
        self.busy_count = 0
        self._stage_of_last = -1

    def _my(self) -> tuple[str, str]:
        return self.s.get("my_call", "").upper(), self.s.get("my_grid", "")[:4].upper()

    def _script(self) -> list[tuple[str, str]]:
        me, grid = self._my()
        # ‹…› = pas encore connu (remplacé dès que la station répond)
        p = self.partner or "‹son indicatif›"
        rs = self.rpt_sent or "‹rapport›"
        rr = self.rpt_rcvd or "‹rapport›"
        if self.role == "cq":
            return [("me", f"CQ {me} {grid}"), ("them", f"{me} {p} {self.p_grid or '‹son locator›'}"),
                    ("me", f"{p} {me} {rs}"), ("them", f"{me} {p} R{rr}"), ("me", f"{p} {me} RR73")]
        return [("me", f"{p} {me} {grid}"), ("them", f"{me} {p} {rr}"),
                ("me", f"{p} {me} R{rs}"), ("them", f"{me} {p} RR73"), ("me", f"{p} {me} 73")]

    def _init_boxes(self):
        self.boxes = [{"who": who, "text": txt, "state": "todo", "count": 0, "t": ""}
                      for who, txt in self._script()]

    def _refresh_box_text(self):
        for b, (_, txt) in zip(self.boxes, self._script()):
            if b["state"] != "done" or not b["text"] or "‹" in b["text"]:
                b["text"] = txt

    def _mark_done(self, i: int, text: str = ""):
        """text = message reçu (case « lui ») ; reçu plusieurs fois -> ×2, ×3…"""
        if 0 <= i < len(self.boxes):
            b = self.boxes[i]
            if b["state"] == "done":
                if not text:
                    return
                b["count"] += 1
            else:
                b["state"], b["count"] = "done", max(1, b["count"])
            if text:
                b["text"] = text
            b["t"] = time.strftime("%H:%M:%S", time.gmtime(self.clock.now()))

    def _set_stage(self, stage: int):
        self.stage = stage
        if stage != self._stage_of_last:
            self.tries = 0
        self._stage_of_last = stage
        self._refresh_box_text()

    def next_message(self) -> str:
        if self.stage < 0 or not self.boxes:
            return ""
        me, grid = self._my()
        if self.stage == 0 and self.role == "cq" and not self.partner:
            return f"CQ {me} {grid}".strip()
        return self._script()[self.stage][1]

    def watchdog_s(self) -> float:
        try:
            m = float(self.s.get("watchdog_min", WATCHDOG_DEFAULT_MIN))
        except (TypeError, ValueError):
            m = WATCHDOG_DEFAULT_MIN
        return 60.0 * max(1.0, min(WATCHDOG_MAX_MIN, m))

    def touch(self):
        self.last_touch = time.monotonic()
        self.watchdog_msg = ""

    def _notice(self, text: str, secs: float = 6.0):
        self.notice, self.notice_until = text, time.monotonic() + secs

    # --- actions de l'opérateur -----------------------------------------
    def can_transmit(self) -> tuple[bool, str]:
        me, grid = self._my()
        if not CALL_RE.match(me) or not GRID_RE.match(grid):
            return False, "Indiquez votre indicatif et votre locator dans Réglages → Décodeur FT8"
        try:
            ft8_tx.pack77(f"CQ {me} {grid}")
        except ft8_tx.Ft8EncodeError as e:
            return False, str(e)
        return True, ""

    def call_station(self, call: str, by_operator: bool = True) -> str:
        """Appeler une station (ou lui répondre si elle m'appelle).
        by_operator=False : appel lancé par l'auto-call -> ne remet PAS le chien de garde à zéro."""
        with self.lock:
            if by_operator:
                self.touch()
            ok, err = self.can_transmit()
            if not ok:
                return err
            call = call.upper()
            st = self.rx.stations.get(call)
            caller = self.callers.get(call)
            if not st and not caller:
                return f"{call} n'a pas été entendu récemment"
            src = caller or st
            last_slot = src.get("slot", src.get("last", 0.0))
            self._reset_qso()
            self.partner = call
            self.p_grid = (st or {}).get("grid", "") or (caller or {}).get("grid", "")
            self.p_snr = src.get("snr")
            self.rpt_sent = fmt_report(self.p_snr)
            self.tx_parity = 1 - slot_parity(last_slot)
            self.t_on = self.clock.now()
            self.cq_running = False
            kind, val = ("", "")
            if caller:
                kind, val = classify(parse_message(caller["msg"]).get("report") or
                                     parse_message(caller["msg"]).get("grid") or "")
            if kind == "grid":                        # il répond à mon CQ / m'appelle avec son locator
                self.role = "cq"
                self._init_boxes()
                self._mark_done(0)
                self._mark_done(1, caller["msg"])
                self._set_stage(2)
            elif kind == "rpt":                        # il m'envoie directement un rapport
                self.role = "caller"
                self.rpt_rcvd = val
                self._init_boxes()
                self._mark_done(0)
                self._mark_done(1, caller["msg"])
                self._set_stage(2)
            elif kind == "rrpt":
                self.role = "cq"
                self.rpt_rcvd = val
                self._init_boxes()
                for i in range(3):
                    self._mark_done(i)
                self._mark_done(3, caller["msg"])
                self._set_stage(4)
            else:
                self.role = "caller"
                self._init_boxes()
                self._set_stage(0)
            self.callers.pop(call, None)
            self.caption = "Appel" if self.stage == 0 else "QSO en cours"
            self.version += 1
            return ""

    def start_cq(self, parity: int | None = None) -> str:
        with self.lock:
            self.touch()
            ok, err = self.can_transmit()
            if not ok:
                return err
            self._reset_qso()
            self.role = "cq"
            self.cq_running = True
            self.auto_call = False
            self.cq_count = 0
            self._auto_session_start()
            now_slot = math.floor(self.clock.now() / SLOT_S) * SLOT_S
            self.tx_parity = parity if parity in (0, 1) else (1 - slot_parity(now_slot)
                                                               if self.clock.now() - now_slot > 2.0
                                                               else slot_parity(now_slot))
            self._init_boxes()
            self._set_stage(0)
            self.caption = "Appel CQ"
            self.version += 1
            return ""

    def stop_cq(self):
        with self.lock:
            self.touch()
            self.cq_running = False
            if self.role == "cq" and not self.partner:
                self._reset_qso()
            self.version += 1

    def set_auto_call(self, flag: bool) -> str:
        with self.lock:
            self.touch()
            if flag:
                ok, err = self.can_transmit()
                if not ok:
                    return err
                self.cq_running = False
                if not self.auto_call:
                    self._auto_session_start()
            self.auto_call = flag
            self.version += 1
            return ""

    # --- arrêt automatique de la session (durée / nombre de QSO) ---------
    def _auto_session_start(self):
        self.auto_t0 = time.monotonic()
        self.auto_qsos = 0
        self.auto_stop_msg = ""

    def _auto_limits(self) -> tuple[int, int]:
        try:
            m = max(0, int(self.s.get("auto_stop_min", 0)))
            q = max(0, int(self.s.get("auto_stop_qsos", 0)))
        except (TypeError, ValueError):
            m, q = 0, 0
        return m, q

    def _check_auto_limits(self) -> bool:
        """True si la limite est atteinte (la session automatique est alors arrêtée)."""
        if not (self.cq_running or self.auto_call):
            return False
        m, q = self._auto_limits()
        why = ""
        if q and self.auto_qsos >= q:
            why = f"{self.auto_qsos} QSO faits"
        elif m and time.monotonic() - self.auto_t0 >= m * 60:
            why = f"durée de {m} min atteinte"
        if not why:
            return False
        mode = "Auto-call" if self.auto_call else "Appel CQ"
        self.auto_stop_msg = f"{mode} arrêté : {why}"
        self.cq_running = False
        self.auto_call = False
        if not (self.partner and self.rpt_rcvd):          # pas d'échange commencé : on s'arrête net
            self._reset_qso()
            self.caption = self.auto_stop_msg
        else:                                             # QSO en cours : on le termine
            self.caption = f"{self.auto_stop_msg} — fin du QSO en cours"
        self._notice(f"⏹ {self.auto_stop_msg}", 15)
        self.version += 1
        return True

    def halt(self) -> None:
        """Échap : coupe l'émission. Avant l'échange des rapports : abandon. Après : on écoute encore."""
        with self.lock:
            self.touch()
            self.cq_running = False
            self.auto_call = False
            if self.partner and self.rpt_sent and self.rpt_rcvd and not self.logged and not self.halted:
                self.halted = True
                self.caption = "Émission arrêtée — écoute (RR73/73 loggera le QSO)"
            else:
                self._end("Abandonné")
            self.version += 1

    def resend(self) -> str:
        with self.lock:
            self.touch()
            if self.stage < 0:
                return "Aucun message à renvoyer"
            self.halted = False
            self.tries = 0
            self.version += 1
            return ""

    def abandon(self):
        with self.lock:
            self.touch()
            self.cq_running = False
            self.auto_call = False
            self._end("Abandonné")
            self.version += 1

    def pick_box(self, i: int) -> str:
        """Clic sur une de mes cases à venir : l'envoyer au prochain tour."""
        with self.lock:
            self.touch()
            if not self.boxes or not (0 <= i < len(self.boxes)) or self.boxes[i]["who"] != "me":
                return "Case non disponible"
            if self.role == "cq" and i == 0 and self.partner:
                return "Case non disponible"
            self._set_stage(i)
            self.halted = False
            self.version += 1
            return ""

    def log_now(self) -> str:
        with self.lock:
            self.touch()
            if not self.partner:
                return "Pas de QSO en cours"
            if not (self.rpt_sent and self.rpt_rcvd):
                return "Rapports pas encore échangés"
            self._log_qso()
            self.version += 1
            return ""

    def dismiss_caller(self, call: str):
        with self.lock:
            self.callers.pop(call.upper(), None)
            self.version += 1

    # --- fin / log -----------------------------------------------------
    def _log_qso(self):
        if self.logged or not self.partner:
            return
        me, grid = self._my()
        dial = self.dial_freq()
        q = {"call": self.partner, "grid": self.p_grid, "rst_sent": self.rpt_sent, "rst_rcvd": self.rpt_rcvd,
             "t_on": self.t_on or self.clock.now(), "t_off": self.clock.now(), "band": band_of(dial),
             "freq_hz": (dial or 0) + int(self.s.get("tx_offset", 1500)) if dial else None,
             "my_call": me, "my_grid": grid, "power": self.power()}
        try:
            self.log.add(q)
        except OSError as e:
            self._notice(f"Impossible d'écrire le journal : {e}", 10)
            return
        self.logged = True
        if self.cq_running or self.auto_call:
            self.auto_qsos += 1
        km = distance_bearing(grid, self.p_grid)[0] if self.p_grid and grid else None
        self.session.insert(0, {"call": self.partner, "grid": self.p_grid, "km": km, "band": q["band"],
                                "sent": self.rpt_sent, "rcvd": self.rpt_rcvd,
                                "time": time.strftime("%H:%M", time.gmtime(q["t_off"]))})
        del self.session[50:]
        self.caption = "Loggé"
        self._notice(f"✔ QSO avec {self.partner} enregistré dans le journal ({self.rpt_sent} / {self.rpt_rcvd})")
        self.rx.version += 1

    def _end(self, caption: str):
        was_cq = self.cq_running
        par = self.tx_parity
        self._reset_qso()
        self.caption = caption
        if was_cq:
            self.tx_parity = par            # le CQ continue dans la même tranche
            self.role = "cq"
            self._init_boxes()
            self._set_stage(0)

    # --- réception -----------------------------------------------------
    def on_decodes(self, entries: list[dict], slot_start: float):
        """Appelé par le récepteur après chaque tranche décodée."""
        with self.lock:
            me, _ = self._my()
            now = self.clock.now()
            for c in [c for c, v in self.callers.items() if now - v["slot"] > CALLER_TTL_S]:
                del self.callers[c]
            if not me:
                return
            partner_heard = False
            for e in entries:
                sender, to = e.get("sender", ""), e.get("to", "")
                if not sender:
                    continue
                if sender == self.partner:
                    if to == me:
                        partner_heard = True
                        self._from_partner(e, slot_start)
                    elif not e.get("is_cq") and to and to != me and self.stage <= 0 and self.role == "caller":
                        self.busy_count += 1
                        self._end(f"{sender} est en contact avec {to}")
                        self.version += 1
                        break
                elif to == me:
                    kind, _ = classify(e.get("report") or e.get("grid") or "")
                    if kind in ("rr73", "73", "rrr") and not self.partner:
                        continue                           # fin de QSO ancien : rien à faire
                    self.callers[sender] = {"call": sender, "msg": e["msg"], "snr": e["snr"], "freq": e["freq"],
                                            "slot": slot_start, "grid": e.get("grid", ""),
                                            "kind": kind, "time": e.get("time", "")}
                    self.version += 1
            # appel CQ : prendre le premier qui répond
            if self.role == "cq" and not self.partner and self.cq_running and not self.halted:
                # ceux qui ont répondu dans les 30 dernières secondes, dans la tranche opposée à mon CQ
                first = sorted((c for c in self.callers.values()
                                if slot_start - c["slot"] <= 2 * SLOT_S and c["kind"] in ("grid", "rpt")
                                and (self.tx_parity is None or slot_parity(c["slot"]) != self.tx_parity)),
                               key=lambda c: (-c["slot"], c["freq"]))
                if first:
                    self._take_caller(first[0], first[0]["slot"])
            self._auto_pick(slot_start)

    def _take_caller(self, c: dict, slot_start: float):
        self.cq_count = 0                       # quelqu'un a répondu : on repart de zéro
        self.partner = c["call"]
        self.p_grid = c.get("grid", "") or self.rx.stations.get(c["call"], {}).get("grid", "")
        self.p_snr = c["snr"]
        self.rpt_sent = fmt_report(self.p_snr)
        self.t_on = self.clock.now()
        self.tx_parity = 1 - slot_parity(slot_start)
        self._mark_done(0)
        if c["kind"] == "rpt":
            self.role = "caller"
            self.rpt_rcvd = c["msg"].split()[-1]
            self._init_boxes()
            self._mark_done(0)
        self._mark_done(1, c["msg"])
        self._set_stage(2)
        self.callers.pop(c["call"], None)
        self.caption = "QSO en cours"
        self.version += 1

    def _from_partner(self, e: dict, slot_start: float):
        kind, val = classify(e.get("report") or e.get("grid") or "")
        self.p_snr = e["snr"]
        if e.get("grid"):
            self.p_grid = e["grid"]
        self.tx_parity = 1 - slot_parity(slot_start)
        msg = e["msg"]
        if self.role == "caller":
            if kind == "rpt":
                self.rpt_rcvd = val
                self._mark_done(0)
                self._mark_done(1, msg)
                if self.stage < 2 or self.stage == 2:
                    self._set_stage(2)
                self.caption = "QSO en cours"
            elif kind == "rrpt":
                self.rpt_rcvd = val
                for i in (0, 1, 2):
                    if self.boxes[i]["state"] != "done":
                        self._mark_done(i)
                self._mark_done(3, msg)
                self._got_final()
            elif kind in ("rr73", "rrr"):
                for i in (0, 1, 2):
                    if self.boxes[i]["state"] != "done":
                        self._mark_done(i)
                self._mark_done(3, msg)
                self._got_final()
            elif kind == "73":
                self._mark_done(3, msg)
                if self.rpt_sent and self.rpt_rcvd:
                    self._log_qso()
                self._finish("Loggé" if self.logged else "Terminé")
            elif kind == "grid":
                self.caption = "Appel"
        else:  # role cq : il a répondu à mon CQ
            if kind == "grid":
                self._mark_done(1, msg)        # il répète son appel : je renvoie mon rapport
                if self.stage != 2:
                    self._set_stage(2)
            elif kind == "rrpt":
                self.rpt_rcvd = val
                for i in (0, 1, 2):
                    if self.boxes[i]["state"] != "done":
                        self._mark_done(i)
                self._mark_done(3, msg)
                self._set_stage(4)
                if self.s.get("auto_log", True):
                    self._log_qso()
                self.caption = "QSO en cours — envoi RR73"
            elif kind in ("73", "rr73", "rrr"):
                if self.rpt_sent and self.rpt_rcvd:
                    self._log_qso()
                self._finish("Loggé" if self.logged else "Terminé")
        self.halted = self.halted and not self.logged
        self.tries = 0                     # il répond : on ne compte que les tours sans réponse
        self.version += 1

    def _got_final(self):
        if self.s.get("auto_log", True) and self.rpt_sent and self.rpt_rcvd:
            self._log_qso()
        if self.halted:
            self._finish("Loggé" if self.logged else "Terminé")
            return
        self._set_stage(4)
        self.finish_after_tx = True
        self.caption = "Loggé — envoi 73" if self.logged else "Envoi 73"

    def _finish(self, caption: str):
        was_cq = self.cq_running
        notice_call = self.partner
        par = self.tx_parity
        self._reset_qso()
        self.caption = caption
        if was_cq:
            self.tx_parity = par            # le CQ continue dans la même tranche
            self.role = "cq"
            self._init_boxes()
            self._set_stage(0)
            self.caption = f"{caption} ({notice_call}) — CQ continue"

    def _auto_pick(self, slot_start: float):
        if self._check_auto_limits():
            return
        if not self.auto_call or self.partner or self.cq_running or self.halted:
            return
        if time.monotonic() - self.last_touch > self.watchdog_s():
            return
        band = band_of(self.dial_freq())
        best = None
        for st in self.rx.stations.values():
            if st.get("last") != slot_start or not st.get("is_cq"):
                continue
            w = self.log.worked.get(st["call"])
            if w and band in w["bands"]:
                continue
            if st["call"] in self._recent_fail:
                continue
            need = 0 if not w else 1                 # jamais contacté d'abord, puis autre bande
            snr = st.get("snr") if st.get("snr") is not None else -30
            if self.s.get("auto_mode") == "far":
                km = st.get("km")                    # sans locator = distance inconnue -> en dernier
                key = (need, -(km if km is not None else -1), -snr)
            else:
                key = (need, -snr)
            if best is None or key < best[0]:
                best = (key, st["call"], st.get("km"), snr)
        if best:
            self.call_station(best[1], by_operator=False)
            self.auto_call = True
            if self.s.get("auto_mode") == "far":
                self.caption = f"Auto-call (plus lointaine) : appel {best[1]}" + (f" à {best[2]} km" if best[2] else "")
            else:
                self.caption = f"Auto-call (plus forte) : appel {best[1]} ({best[3]} dB)"

    # --- émission -------------------------------------------------------
    def message_for_slot(self, slot_start: float) -> str:
        """Message à émettre dans cette tranche (ou '')."""
        with self.lock:
            self._check_auto_limits()
            if self.halted or self.stage < 0 or self.tx_parity is None:
                return ""
            if slot_parity(slot_start) != self.tx_parity:
                return ""
            idle_s = time.monotonic() - self.last_touch
            if idle_s > self.watchdog_s():
                exchange_started = bool(self.partner and self.rpt_rcvd)
                if not exchange_started:
                    if self.cq_running or self.auto_call or self.stage >= 0:
                        self.watchdog_msg = (f"Arrêté par le chien de garde ({self.watchdog_s() / 60:g} min sans action) — "
                                             "relancez Appel CQ ou Auto-call")
                        self.cq_running = False
                        self.auto_call = False
                        self._end("Arrêté par le chien de garde")
                        self.version += 1
                    return ""
            msg = self.next_message()
            if not msg:
                return ""
            max_tries = int(self.s.get("max_tries", 4))
            if msg == self.last_sent and not (self.role == "cq" and not self.partner):
                if self.tries >= max_tries:
                    who = self.partner
                    if self.auto_call and who:
                        self._recent_fail.add(who)
                    self._end("Pas de réponse")
                    self.version += 1
                    return ""
            return msg

    def tx_started(self, msg: str, slot_start: float):
        with self.lock:
            if msg == self.last_sent:
                self.tries += 1
            else:
                self.tries = 1
            self.last_sent = msg
            if self.role == "cq" and not self.partner:
                self.cq_count += 1
            if 0 <= self.stage < len(self.boxes):
                for b in self.boxes:
                    if b["state"] in ("tx", "wait"):
                        b["state"] = "todo" if b["state"] == "tx" else b["state"]
                b = self.boxes[self.stage]
                b["state"] = "tx"
                b["text"] = msg
            self.on_air = {"msg": msg, "slot": slot_start, "t0": time.monotonic()}
            self.rx.add_tx_line(msg, slot_start, int(self.s.get("tx_offset", 1500)))
            self.version += 1

    def tx_finished(self, completed: bool):
        with self.lock:
            if self.on_air is None and completed:
                return                      # déjà traité (fin normale + sécurité)
            self.on_air = None
            if 0 <= self.stage < len(self.boxes):
                b = self.boxes[self.stage]
                if completed:
                    if b["state"] == "tx":
                        b["state"] = "done"
                        b["count"] += 1
                        b["t"] = time.strftime("%H:%M:%S", time.gmtime(self.clock.now()))
                    nxt = self.stage + 1
                    if nxt < len(self.boxes) and self.boxes[nxt]["state"] != "done":
                        self.boxes[nxt]["state"] = "wait"
                else:
                    b["state"] = "todo"
            if completed and self.finish_after_tx:
                self._finish("Loggé" if self.logged else "Terminé")
            elif completed and self.role == "cq" and self.stage == 4 and self.partner:
                if self.s.get("auto_log", True):
                    self._log_qso()
                self._finish("Loggé" if self.logged else "Terminé")
            self.version += 1

    def tx_failed(self, reason: str):
        with self.lock:
            self.on_air = None
            self.cq_running = False
            self.auto_call = False
            self._end(f"Émission impossible : {reason}")
            self.version += 1

    # --- fréquence TX ---------------------------------------------------
    def choose_offset(self):
        """Mode automatique : se placer dans le plus grand trou entre 300 et 2700 Hz."""
        if not self.s.get("tx_offset_auto", True):
            return
        now = self.clock.now()
        occ = [st["freq"] for st in self.rx.stations.values()
               if now - st.get("last", 0) < 45 and st.get("freq")]
        cur = int(self.s.get("tx_offset", 1500))
        if not occ:
            return
        if min(abs(cur - f) for f in occ) >= 70 and 300 <= cur <= 2700:
            return
        best, best_d = cur, -1
        for f in range(400, 2601, 10):
            d = min(abs(f - o) for o in occ)
            d = min(d, 120) - abs(f - 1500) / 1000.0      # à égalité, rester près du centre
            if d > best_d:
                best, best_d = f, d
        self.s["tx_offset"] = best

    def audio_for(self, msg: str, fs: int = 48000):
        f0 = int(self.s.get("tx_offset", 1500))
        if self._audio_cache and self._audio_cache[0] == msg and self._audio_cache[1] == f0:
            return self._audio_cache[2]
        audio = ft8_tx.build_audio(msg, f0, fs)
        self._audio_cache = (msg, f0, audio)
        return audio

    # --- état pour la page ---------------------------------------------
    def snapshot(self) -> dict:
        with self.lock:
            me, grid = self._my()
            km = az = None
            if self.partner and self.p_grid and grid:
                km, az = distance_bearing(grid, self.p_grid)
            now_m = time.monotonic()
            on_air = None
            if self.on_air:
                on_air = {"msg": self.on_air["msg"], "left": round(max(0.0, 12.64 - (now_m - self.on_air["t0"])), 1)}
            callers = sorted(self.callers.values(), key=lambda c: c["slot"])
            return {
                "partner": self.partner, "grid": self.p_grid, "km": km, "az": az, "role": self.role,
                "caption": self.caption, "boxes": self.boxes, "stage": self.stage,
                "rpt_sent": self.rpt_sent, "rpt_rcvd": self.rpt_rcvd, "tries": self.tries,
                "max_tries": int(self.s.get("max_tries", 4)), "next_msg": self.next_message(),
                "tx_parity": self.tx_parity, "halted": self.halted, "logged": self.logged,
                "cq_running": self.cq_running, "cq_count": self.cq_count, "auto_call": self.auto_call,
                "tx_offset": int(self.s.get("tx_offset", 1500)), "tx_offset_auto": bool(self.s.get("tx_offset_auto", True)),
                "tx_level": int(self.s.get("tx_level", 30)), "auto_log": bool(self.s.get("auto_log", True)),
                "auto_mode": "far" if self.s.get("auto_mode") == "far" else "strong",
                "auto_stop_min": self._auto_limits()[0], "auto_stop_qsos": self._auto_limits()[1],
                "auto_elapsed": int(now_m - self.auto_t0) if (self.cq_running or self.auto_call) and self.auto_t0 else 0,
                "auto_qsos": self.auto_qsos, "auto_stop_msg": self.auto_stop_msg,
                "callers": [{k: c[k] for k in ("call", "msg", "snr", "freq", "grid", "time")} for c in callers[:5]],
                "session": self.session[:20],
                "on_air": on_air,
                "watchdog_left": max(0, int(self.watchdog_s() - (now_m - self.last_touch))),
                "watchdog_min": self.watchdog_s() / 60,
                "watchdog_msg": self.watchdog_msg,
                "notice": self.notice if now_m < self.notice_until else "",
                "log_count": sum(1 for _ in self.log.worked),
            }
