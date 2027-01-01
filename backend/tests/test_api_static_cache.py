"""Eigene Skripte und Stylesheets: immer aktuell, aber nicht jedes Mal
neu uebertragen (no-cache + ETag statt no-store, 01.01.2027)."""
import os
import time

import pytest


@pytest.fixture
def frontend(tmp_path, monkeypatch):
    from routers import static
    (tmp_path / "js").mkdir()
    (tmp_path / "css").mkdir()
    (tmp_path / "js" / "probe.js").write_text("var a = 1;\n", encoding="utf-8")
    (tmp_path / "css" / "probe.css").write_text("body { color: red }\n", encoding="utf-8")
    monkeypatch.setattr(static, "_FRONTEND", tmp_path)
    return tmp_path


@pytest.mark.parametrize("url, typ", [
    ("/js/probe.js", "application/javascript"),
    ("/css/probe.css", "text/css"),
])
def test_unveraendert_gibt_304_ohne_inhalt(client, frontend, url, typ):
    r = client.get(url)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(typ)
    assert r.headers["cache-control"] == "no-cache"
    etag = r.headers["etag"]

    r2 = client.get(url, headers={"If-None-Match": etag})
    assert r2.status_code == 304
    assert r2.content == b""
    assert r2.headers["etag"] == etag
    assert r2.headers["cache-control"] == "no-cache"

    # Browser und Proxys schicken den Validator auch schwach oder als Liste
    assert client.get(url, headers={"If-None-Match": f'W/{etag}'}).status_code == 304
    assert client.get(url, headers={"If-None-Match": f'"alt", {etag}'}).status_code == 304
    assert client.get(url, headers={"If-None-Match": '"alt"'}).status_code == 200


def test_geaenderte_datei_kommt_sofort(client, frontend):
    """Der Grund, warum hier einmal no-store stand: eine geaenderte Datei
    darf nie aus dem Zwischenspeicher kommen."""
    r = client.get("/js/probe.js")
    etag = r.headers["etag"]

    f = frontend / "js" / "probe.js"
    f.write_text("var a = 2; // geaendert\n", encoding="utf-8")
    spaeter = time.time() + 5
    os.utime(f, (spaeter, spaeter))

    r2 = client.get("/js/probe.js", headers={"If-None-Match": etag})
    assert r2.status_code == 200
    assert b"geaendert" in r2.content
    assert r2.headers["etag"] != etag


def test_fremdbibliotheken_und_html_unveraendert(client, login):
    assert "immutable" in client.get("/js/pdf.min.js").headers["cache-control"]
    login()
    assert client.get("/").headers["cache-control"] == "no-store"
