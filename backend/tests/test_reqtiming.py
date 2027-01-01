"""Zeitmessung der Abrufe (core/reqtiming.py), Sitzungspruefung einmal je
Abruf und last_seen hoechstens einmal je Minute."""
import logging
from urllib.parse import quote

from core import reqtiming, sessiondb


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "core.reqtiming"]


def test_slow_request_gets_its_own_line(caplog):
    caplog.set_level(logging.INFO, logger="core.reqtiming")
    reqtiming.record("/api/albums", 30, 200)
    reqtiming.record("/api/albums", 900, 200)
    reqtiming.record("/js/album.js", 5000, 200)      # kein API-Pfad
    lines = _lines(caplog)
    assert len(lines) == 1 and "900 ms" in lines[0] and "/api/albums" in lines[0]


def test_longpoll_is_not_reported_as_slow(caplog):
    """Der Long-Poll haelt die Antwort absichtlich bis zu 25 s offen."""
    caplog.set_level(logging.INFO, logger="core.reqtiming")
    reqtiming.record("/api/notify/pull", 25004, 200)
    assert _lines(caplog) == []
    reqtiming.record("/api/notify/list", 25004, 200)      # der Rest weiter
    assert len(_lines(caplog)) == 1


def test_thumbnails_are_summarised_not_listed(caplog):
    caplog.set_level(logging.INFO, logger="core.reqtiming")
    reqtiming.flush()
    caplog.clear()
    for i, ms in enumerate([4, 6, 8, 10, 200]):
        reqtiming.record("/api/thumbnail/shared/a/b.jpg", ms, 200, now=100.0 + i)
    assert _lines(caplog) == []                      # Schub noch offen
    reqtiming.record("/api/thumbnail/shared/a/c.jpg", 12, 200,
                     now=100.0 + reqtiming.BATCH_SECONDS)
    lines = _lines(caplog)
    assert len(lines) == 1
    assert "Bildabrufe: 6" in lines[0] and "Maximum 200 ms" in lines[0]
    # Danach beginnt ein neuer Schub
    caplog.clear()
    reqtiming.record("/api/thumbnail/shared/a/d.jpg", 5, 200, now=500.0)
    assert _lines(caplog) == []
    reqtiming.flush()
    assert "Bildabrufe: 1" in _lines(caplog)[0]


def test_session_looked_up_once_per_request(client, login, personal_album, monkeypatch):
    login()
    calls = []
    real = sessiondb.get
    monkeypatch.setattr(sessiondb, "get", lambda t: calls.append(1) or real(t))
    r = client.get(f"/api/album/personal/{quote(personal_album)}")
    assert r.status_code == 200
    assert len(calls) == 1


def test_last_seen_written_at_most_once_a_minute(client, login, monkeypatch):
    login()
    token = client.cookies.get("mpd_session")
    first = sessiondb.get(token).last_seen
    t = [first + 5]
    monkeypatch.setattr(sessiondb.time, "time", lambda: t[0])
    sessiondb.get(token)
    assert sessiondb.get(token).last_seen == first          # 5 s: kein Schreiben
    t[0] = first + sessiondb._LAST_SEEN_STEP_S + 1
    sessiondb.get(token)                                    # schreibt
    assert sessiondb.get(token).last_seen == t[0]


def test_logged_out_session_is_rejected_at_once(client, login):
    """Gegenprobe zur Ablage in request.state: gilt nur fuer EINEN Abruf."""
    login()
    assert client.get("/api/albums").status_code == 200
    client.post("/api/logout")
    assert client.get("/api/albums").status_code == 401
