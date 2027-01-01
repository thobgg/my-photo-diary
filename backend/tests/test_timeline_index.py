"""Zeitstrahl-Index: ein Bau je Bestand, auch wenn viele Abrufe warten.

Anlass (Log 31.12.2026, 23:05): nach einem Upload bauten acht Abrufe
denselben Index gleichzeitig, jeder 34 bis 35 s."""
import asyncio
import threading
import time
from pathlib import Path

import pytest

from core import timeline_index


@pytest.fixture
def langsamer_bau(monkeypatch):
    """Ersetzt das Ablaufen des Dateibaums durch einen zaehlenden Bau."""
    zaehler = {"n": 0}
    lock = threading.Lock()

    def _build(base):
        with lock:
            zaehler["n"] += 1
            n = zaehler["n"]
        time.sleep(0.2)
        return [{"bau": n}]

    monkeypatch.setattr(timeline_index, "_build", _build)
    timeline_index.invalidate_timeline_index()
    with timeline_index._lock:
        timeline_index._index.clear()
    yield zaehler
    with timeline_index._lock:
        timeline_index._index.clear()


def test_threads_teilen_sich_einen_bau(langsamer_bau):
    base = Path("/bestand-a")
    ergebnisse = []
    threads = [threading.Thread(target=lambda: ergebnisse.append(timeline_index.get_index(base)))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert langsamer_bau["n"] == 1
    assert all(e is ergebnisse[0] for e in ergebnisse)


def test_routen_teilen_sich_einen_bau_und_einen_thread(langsamer_bau):
    base = Path("/bestand-b")

    async def _lauf():
        return await asyncio.gather(*(timeline_index.get_index_async(base) for _ in range(8)))

    ergebnisse = asyncio.run(_lauf())
    assert langsamer_bau["n"] == 1
    assert all(e is ergebnisse[0] for e in ergebnisse)
    assert timeline_index._pending == {}


def test_zwei_bestaende_bauen_unabhaengig(langsamer_bau):
    async def _lauf():
        return await asyncio.gather(timeline_index.get_index_async(Path("/bestand-c")),
                                    timeline_index.get_index_async(Path("/bestand-d")))

    a, b = asyncio.run(_lauf())
    assert langsamer_bau["n"] == 2
    assert a is not b


def test_schreiben_waehrend_des_baus_baut_neu(langsamer_bau):
    """Wer waehrend des Baus schreibt, muss seine Aenderung sehen: der
    ueberholte Stand wird nicht abgelegt, der Abruf baut noch einmal."""
    base = Path("/bestand-e")
    ergebnis = []
    t = threading.Thread(target=lambda: ergebnis.append(timeline_index.get_index(base)))
    t.start()
    time.sleep(0.05)                       # Bau 1 laeuft
    timeline_index.invalidate_timeline_index()
    t.join()
    assert langsamer_bau["n"] == 2
    assert ergebnis[0] == [{"bau": 2}]
    assert timeline_index.get_index(base) is ergebnis[0]   # liegt jetzt vor
    assert langsamer_bau["n"] == 2


def test_hintergrundbau_verwirft_ueberholten_stand(langsamer_bau):
    base = Path("/bestand-f")
    key = str(base)
    timeline_index._rebuild_in_background(base, key)
    time.sleep(0.05)
    timeline_index.invalidate_timeline_index()
    for _ in range(50):
        with timeline_index._lock:
            if key not in timeline_index._building:
                break
        time.sleep(0.02)
    with timeline_index._lock:
        assert key not in timeline_index._index
