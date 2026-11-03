"""Paketquelle fuer das Paket-Zentrum (13.10.2026): nur direkte Anfragen
aus dem Heimnetz, nichts ueber den Reverse-Proxy, nur bekannte Dateinamen."""
import pytest
from starlette.requests import Request


def _req(host, headers=()):
    return Request({"type": "http", "method": "GET", "path": "/paketquelle/index.json",
                    "headers": [(k.encode(), v.encode()) for k, v in headers],
                    "client": (host, 50000), "query_string": b""})


@pytest.mark.parametrize("host", ["192.168.1.20", "172.17.0.1", "10.0.0.5", "127.0.0.1",
                                  "::1", "::ffff:192.168.1.20"])
def test_heimnetz_darf(host):
    from routers.paketquelle import _nur_heimnetz
    _nur_heimnetz(_req(host))                       # wirft nicht


@pytest.mark.parametrize("host,headers", [
    ("203.0.113.7", ()),                                     # direkt aus dem Internet
    ("8.8.8.8", ()),
    ("100.64.1.1", ()),                                      # Provider-NAT, nicht dein Netz
    ("::ffff:8.8.8.8", ()),
    ("172.17.0.1", (("x-forwarded-for", "203.0.113.7"),)),   # ueber den Reverse-Proxy
    ("127.0.0.1", (("x-real-ip", "203.0.113.7"),)),
    ("192.168.1.20", (("forwarded", "for=203.0.113.7"),)),
    ("testclient", ()),                                      # keine Adresse
])
def test_von_aussen_404(host, headers):
    from fastapi import HTTPException
    from routers.paketquelle import _nur_heimnetz
    with pytest.raises(HTTPException) as e:
        _nur_heimnetz(_req(host, headers))
    assert e.value.status_code == 404


def test_auslieferung_nur_bekannte_namen(tmp_path, monkeypatch):
    import config
    from fastapi import HTTPException
    from routers import paketquelle as pq
    monkeypatch.setattr(config, "USERS_JSON_PATH", tmp_path / "users.json")
    d = pq.quelle_dir()
    d.mkdir()
    (d / "index.json").write_text('{"packages": []}', encoding="utf-8")
    (d / "MPD-3.0.500-28.spk").write_bytes(b"spk")
    (d / "geheim.txt").write_text("x", encoding="utf-8")

    assert str(pq._datei(_req("192.168.1.20"), "index.json").path) == str(d / "index.json")
    assert pq._datei(_req("192.168.1.20"), "MPD-3.0.500-28.spk").media_type == "application/octet-stream"
    for name in ("geheim.txt", "../users.json", "MPD-Alt-3.0.470-28.spk"):
        with pytest.raises(HTTPException):
            pq._datei(_req("192.168.1.20"), name)


def test_ohne_anmeldung_erreichbar_aber_testclient_ist_kein_heimnetz(client):
    """Kein Login noetig (Paket-Zentrum hat keine Session) — die Middleware
    laesst durch, der Router entscheidet. TestClient hat keine IP → 404,
    nicht 401."""
    assert client.get("/paketquelle/index.json").status_code == 404
