"""
Capture audio partagée pour LOCAL REMOTE FTX-1.

Sous Linux (ALSA), une carte son ouverte en direct n'accepte qu'UN seul programme / flux.
Le serveur a pourtant plusieurs utilisateurs de l'entrée du poste en même temps : le son envoyé
à chaque navigateur (WebRTC) et le décodeur FT8. On ouvre donc la carte UNE seule fois et on
distribue chaque bloc à tous les abonnés. Sous Windows, ça marche aussi (et c'est plus léger).

Usage (remplace sd.InputStream) :
    sub = hub.open_input(device, callback)   # callback(indata, frames, time_info, status)
    sub.start() ; sub.latency ; sub.stop() ; sub.close()
"""
import logging
import threading

log = logging.getLogger("ftx1")


class Subscription:
    """Se comporte comme un sd.InputStream pour l'abonné (start/stop/close/latency)."""

    def __init__(self, hub: "CaptureHub", device, callback):
        self.hub, self.device, self.callback = hub, device, callback
        self.active = False

    def start(self):
        if not self.active:
            self.hub._subscribe(self)
            self.active = True

    def stop(self):
        if self.active:
            self.active = False
            self.hub._unsubscribe(self)

    def close(self):
        self.stop()

    @property
    def latency(self) -> float:
        return self.hub.latency(self.device)


class CaptureHub:
    def __init__(self, samplerate: int, blocksize: int, latency="high"):
        self.samplerate = samplerate
        self.blocksize = blocksize
        self.latency_mode = latency
        self._lock = threading.RLock()
        self._devs: dict = {}          # device -> {"stream", "subs": [Subscription], "channels"}

    def open_input(self, device, callback) -> Subscription:
        return Subscription(self, device, callback)

    # --- interne ---------------------------------------------------------
    def _subscribe(self, sub: Subscription):
        import sounddevice as sd
        with self._lock:
            entry = self._devs.get(sub.device)
            if entry is None:
                info = sd.query_devices(sub.device)
                channels = 2 if info["max_input_channels"] >= 2 else 1
                entry = {"subs": [], "channels": channels, "stream": None}
                stream = sd.InputStream(device=sub.device, samplerate=self.samplerate, channels=channels,
                                        dtype="int16", blocksize=self.blocksize, latency=self.latency_mode,
                                        callback=self._make_callback(entry))
                entry["stream"] = stream
                self._devs[sub.device] = entry
                entry["subs"].append(sub)
                try:
                    stream.start()
                except Exception:
                    del self._devs[sub.device]
                    raise
                log.info("Capture audio ouverte (carte %s, %d canal/canaux)", sub.device, channels)
            else:
                entry["subs"].append(sub)

    def _unsubscribe(self, sub: Subscription):
        with self._lock:
            entry = self._devs.get(sub.device)
            if not entry:
                return
            if sub in entry["subs"]:
                entry["subs"].remove(sub)
            if not entry["subs"]:
                del self._devs[sub.device]
                try:
                    entry["stream"].stop()
                    entry["stream"].close()
                except Exception:
                    pass
                log.info("Capture audio fermée (carte %s)", sub.device)

    def _make_callback(self, entry: dict):
        def callback(indata, frames, time_info, status):
            for sub in list(entry["subs"]):
                try:
                    sub.callback(indata, frames, time_info, status)
                except Exception as e:          # un abonné en erreur ne coupe pas les autres
                    log.debug("Abonné audio en erreur : %s", e)
        return callback

    def latency(self, device) -> float:
        entry = self._devs.get(device)
        try:
            return float(entry["stream"].latency) if entry else 0.0
        except Exception:
            return 0.0

    def subscribers(self, device) -> int:
        entry = self._devs.get(device)
        return len(entry["subs"]) if entry else 0

    def close_all(self):
        """Avant une réinitialisation de PortAudio : ferme toutes les captures."""
        with self._lock:
            for dev, entry in list(self._devs.items()):
                for sub in entry["subs"]:
                    sub.active = False
                try:
                    entry["stream"].stop()
                    entry["stream"].close()
                except Exception:
                    pass
            self._devs.clear()
