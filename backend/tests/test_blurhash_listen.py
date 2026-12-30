"""BlurHash in Albenliste und Erinnerungen (additiv 30.12.2026).

Beide Antworten tragen den Platzhalter-Wert, den die album.json fuer das
Foto schon enthaelt — die App zeigt ihn, bis das Bild geladen ist.
"""
from urllib.parse import quote


def _alben(client):
    body = client.get("/api/albums").json()
    return body["albums"] if isinstance(body, dict) else body


def test_albenliste_traegt_blurhash_des_titelbilds(client, login, personal_album):
    login()
    # Das Oeffnen traegt Aufloesung und BlurHash in die album.json ein.
    assert client.get(f"/api/album/personal/{quote(personal_album)}").status_code == 200

    eintrag = next(a for a in _alben(client) if a["name"] == personal_album)
    assert isinstance(eintrag["thumbnail_blurhash"], str)
    assert len(eintrag["thumbnail_blurhash"]) >= 6


def test_albenliste_rechnet_blurhash_fuer_cover_datei(client, login, personal_album):
    """Titelbild als eigene Datei (cover.<ext>), kein Element des Albums:
    der Wert kommt aus der Datei."""
    import config
    from tests.conftest import ADMIN, make_jpeg

    base = config.PHOTO_PATH_SHARED.parent / f"personal-{ADMIN[0]}" / personal_album
    make_jpeg(base / "cover.jpg", color=(200, 60, 30))
    login()
    url = f"/api/album/personal/{quote(personal_album)}"
    album = client.get(url).json()
    r = client.post(f"{url}/update", json={
        "version": album.get("version", "1.4"),
        "meta": dict(album["meta"], thumbnail="cover.jpg"),
        "elements": [e for e in album["elements"] if e.get("file") != "cover.jpg"],
    })
    assert r.status_code == 200, r.text

    eintrag = next(a for a in _alben(client) if a["name"] == personal_album)
    assert isinstance(eintrag["thumbnail_blurhash"], str)
    assert len(eintrag["thumbnail_blurhash"]) >= 6


def test_albenliste_fehlende_titelbild_datei_liefert_null(client, login, personal_album):
    login()
    url = f"/api/album/personal/{quote(personal_album)}"
    album = client.get(url).json()
    meta = dict(album["meta"], thumbnail="gibt-es-nicht.jpg")
    r = client.post(f"{url}/update", json={
        "version": album.get("version", "1.4"), "meta": meta,
        "elements": album["elements"],
    })
    assert r.status_code == 200, r.text

    eintrag = next(a for a in _alben(client) if a["name"] == personal_album)
    assert eintrag["thumbnail_blurhash"] is None


def test_erinnerung_traegt_blurhash(client, login, personal_album):
    from datetime import date as _d
    import config
    from tests.conftest import ADMIN, make_jpeg

    today = _d.today()
    fn = f"{today.year - 1:04d}-{today.month:02d}-{today.day:02d}_10-00-00.jpg"
    base = config.PHOTO_PATH_SHARED.parent / f"personal-{ADMIN[0]}" / personal_album
    make_jpeg(base / fn)

    login()
    url = f"/api/album/personal/{quote(personal_album)}"
    meta = client.get(url).json()["meta"]
    r = client.post(f"{url}/update", json={
        "version": "1.4", "meta": meta,
        "elements": [{"id": "0001", "type": "photo", "file": fn}],
    })
    assert r.status_code == 200, r.text
    # Oeffnen traegt den BlurHash in die album.json ein.
    assert client.get(url).status_code == 200

    assert client.put("/api/settings/me",
                      json={"memories_scope": "personal"}).status_code == 200
    try:
        from routers import memories as _m
        _m._MEMORIES_CACHE.clear()
        body = client.get("/api/memories").json()
        # Andere Tests legen dieselbe Datei in anderen Alben ab — nach
        # Album filtern.
        fotos = [p for y in body["years"] for p in y["photos"]
                 if p["filename"] == fn and p["album"] == personal_album]
        assert fotos, body
        assert isinstance(fotos[0]["blurhash"], str) and len(fotos[0]["blurhash"]) >= 6
    finally:
        client.put("/api/settings/me", json={"memories_scope": "both"})


def test_suchtreffer_traegt_blurhash(client, login, personal_album):
    import config
    from tests.conftest import ADMIN
    from routers import search as _s

    login()
    url = f"/api/album/personal/{quote(personal_album)}"
    # Oeffnen traegt den BlurHash in die album.json ein.
    album = client.get(url).json()
    wort = "Blurhashsuchwort"
    r = client.post(f"{url}/update", json={
        "version": album.get("version", "1.4"), "meta": album["meta"],
        "elements": [
            {"id": "0001", "type": "photo", "file": "p1.jpg"},
            {"id": "0002", "type": "text", "text": f"Ein Tag mit {wort} am See."},
        ],
    })
    assert r.status_code == 200, r.text
    assert client.get(url).status_code == 200

    _s.invalidate_search_index()
    _s._build_index_sync(config.PHOTO_PATH_SHARED.parent / f"personal-{ADMIN[0]}", ADMIN[0])
    r = client.get(f"/api/search?q={wort}")
    assert r.status_code == 200, r.text
    treffer = [t for t in r.json()["results"] if t["album"] == personal_album and t["type"] == "text"]
    assert treffer, r.json()
    assert treffer[0]["context_photo"] == "p1.jpg"
    assert isinstance(treffer[0]["blurhash"], str) and len(treffer[0]["blurhash"]) >= 6
