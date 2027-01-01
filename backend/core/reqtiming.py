"""
core/reqtiming.py

Dauer der API-Abrufe messen, damit auf die Frage „warum ist es langsam?"
eine Zahl im Log steht.

Zwei Arten von Zeilen:
  * Jeder Abruf ab SLOW_MS einzeln („Langsamer Abruf").
  * Bildabrufe (/api/thumbnail) gesammelt: Anzahl, Median, 95-%-Wert und
    Maximum je Schub — einzeln waeren das hunderte Zeilen je Album.

Gemessen wird in main.py vom Eingang des Abrufs bis zum Beginn der
Antwort (Sitzungspruefung, Router, ggf. Erzeugen des Vorschaubilds).
Die Uebertragung zum Geraet ist NICHT enthalten — die haengt am Netz des
Clients, nicht am Server.
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)

SLOW_MS = 500          # ab hier bekommt ein Abruf eine eigene Zeile
BATCH_SECONDS = 60     # ein Schub Bildabrufe wird spaetestens danach gemeldet
BATCH_MAX = 500        # … oder wenn so viele zusammengekommen sind

_THUMB_PREFIX = "/api/thumbnail/"

# Abrufe, die ABSICHTLICH lange offen bleiben: Der Long-Poll der
# Benachrichtigungen wartet bis zu 25 s auf ein Ereignis. Als „Langsamer
# Abruf" gemeldet, stand er in zwei Tagen 102-mal im Log und verdeckte die
# echten.
_WAITING = ("/api/notify/pull",)

_lock = threading.Lock()
_samples: list = []
_batch_start = 0.0


def _summary(samples: list) -> str:
    s = sorted(samples)
    n = len(s)
    median = s[n // 2]
    p95 = s[min(n - 1, int(n * 0.95))]
    return "Bildabrufe: %d, Median %d ms, 95 %% unter %d ms, Maximum %d ms" % (
        n, median, p95, s[-1])


def record(path: str, ms: float, status: int, now: float = None) -> None:
    """Einen Abruf verbuchen. `now` nur fuer Tests."""
    if not path.startswith("/api/"):
        return
    if ms >= SLOW_MS and path not in _WAITING:
        logger.info("Langsamer Abruf: %d ms, HTTP %s, %s", ms, status, path)
    if not path.startswith(_THUMB_PREFIX):
        return

    global _batch_start
    now = time.monotonic() if now is None else now
    done = None
    with _lock:
        if not _samples:
            _batch_start = now
        _samples.append(ms)
        if len(_samples) >= BATCH_MAX or now - _batch_start >= BATCH_SECONDS:
            done = list(_samples)
            _samples.clear()
    if done:
        logger.info(_summary(done))


def flush() -> None:
    """Offenen Schub melden (Nachtjob/Tests) — sonst wartet er auf den
    naechsten Bildabruf."""
    with _lock:
        done = list(_samples)
        _samples.clear()
    if done:
        logger.info(_summary(done))
