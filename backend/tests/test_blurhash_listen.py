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


def test_albenliste_ohne_titelbild_element_liefert_null(client, login, personal_album):
    login()
    url = f"/api/album/personal/{quote(personal_album)}"
    album = client.get(url).json()
    meta = dict(album["meta"], thumbnail="cover.jpg")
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
