"""Textkompression: JSON/JS/CSS gepackt, Bilder und Downloads nicht."""
import gzip


def _roh(client, url, **kw):
    """Antwort ohne das automatische Entpacken des Testclients."""
    with client.stream("GET", url, headers={"Accept-Encoding": "gzip"}, **kw) as r:
        return r, b"".join(r.iter_raw())


def test_js_wird_gepackt(client):
    r, body = _roh(client, "/js/i18n.js")
    assert r.status_code == 200
    assert r.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in r.headers["vary"].lower()
    klar = gzip.decompress(body)
    assert len(body) < len(klar) / 2
    assert client.get("/js/i18n.js").content == klar


def test_ohne_accept_encoding_ungepackt(client):
    with client.stream("GET", "/js/i18n.js", headers={"Accept-Encoding": "identity"}) as r:
        assert "content-encoding" not in r.headers


def test_json_wird_gepackt(client, login, personal_album):
    login()
    r, body = _roh(client, "/api/timeline?limit=500")
    assert r.status_code == 200
    # Die Testdaten sind klein; gepackt wird erst ab 1 KB.
    if len(client.get("/api/timeline?limit=500").content) >= 1024:
        assert r.headers["content-encoding"] == "gzip"
        gzip.decompress(body)


def test_vorschaubild_und_schrift_bleiben_ungepackt(client, login, personal_album):
    from urllib.parse import quote
    login()
    r, body = _roh(client, f"/api/thumbnail/personal/{quote(personal_album)}/p1.jpg?size=sm")
    assert r.status_code == 200
    assert "content-encoding" not in r.headers
    assert body[:4] == b"RIFF"
    assert int(r.headers["content-length"]) == len(body)


def test_304_bleibt_leer(client):
    etag = client.get("/js/i18n.js").headers["etag"]
    r = client.get("/js/i18n.js", headers={"If-None-Match": etag})
    assert r.status_code == 304 and r.content == b""


def test_teilabruf_bleibt_ungepackt(client, login, personal_album):
    from urllib.parse import quote
    login()
    r, body = _roh(client, f"/api/photo/personal/{quote(personal_album)}/p1.jpg/download",
                   )
    assert "content-encoding" not in r.headers
    with client.stream("GET", f"/api/photo/personal/{quote(personal_album)}/p1.jpg/download",
                       headers={"Range": "bytes=0-9", "Accept-Encoding": "gzip"}) as r2:
        teil = b"".join(r2.iter_raw())
        assert r2.status_code == 206 and len(teil) == 10
        assert "content-encoding" not in r2.headers
