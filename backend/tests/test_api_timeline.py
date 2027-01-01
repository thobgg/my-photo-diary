"""GET /api/timeline (additiv 09/2026): chronologische Medienansicht.

Voller Roundtrip durch die echte App: Datumsquellen (filename/mtime),
referenced-Flag für unkuratierte Dateien, Cursor-Paging, Invalidierung
nach Album-Update, Modul-Gating, URL-Schema wie in der Album-Antwort."""
from urllib.parse import quote

from core import timeline_index
from tests.conftest import ADMIN, make_jpeg
from tests.test_api_modules import _upsert_user


def _items(client, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    r = client.get("/api/timeline" + (f"?{q}" if q else ""))
    assert r.status_code == 200, r.text
    return r.json()


def test_timeline_requires_auth(client):
    assert client.get("/api/timeline").status_code == 401


def test_timeline_lists_album_photos(client, login, personal_album):
    timeline_index.invalidate_timeline_index()
    login()
    data = _items(client)
    mine = [i for i in data["items"] if i["album"] == personal_album]
    assert {i["file"] for i in mine} == {"p1.jpg", "p2.jpg"}
    for i in mine:
        # p1/p2 haben weder Datums-Dateinamen noch EXIF → mtime
        assert i["date_source"] == "mtime"
        assert i["type"] == "photo"
        assert i["referenced"] is True
        assert i["locked"] is False
        assert i["space"] == "personal"
        enc = f"{quote(personal_album)}/{i['file']}"
        assert i["thumbnails"]["full"].startswith(
            f"/api/thumbnail/personal/{enc}?size=full")  # + &v=<cachekey>
        assert i["original"] == f"/api/photo/personal/{enc}/download"
    # absteigend sortiert
    dates = [i["date"] for i in data["items"]]
    assert dates == sorted(dates, reverse=True)


def test_timeline_unreferenced_and_filename_date(client, login, personal_album):
    """Datei im Ordner ohne album.json-Eintrag: taucht mit
    referenced=false auf; Datums-Dateiname liefert Uhrzeit + Quelle."""
    import config
    base = config.PHOTO_PATH_SHARED.parent / f"personal-{ADMIN[0]}" / personal_album
    make_jpeg(base / "2019-07-03_14-25-36.jpg")
    timeline_index.invalidate_timeline_index()

    login()
    data = _items(client)
    extra = next(i for i in data["items"]
                 if i["album"] == personal_album and i["file"] == "2019-07-03_14-25-36.jpg")
    assert extra["referenced"] is False
    assert extra["date_source"] == "filename"
    assert extra["date"] == "2019-07-03T14:25:36"


def test_timeline_cursor_paging(client, login, personal_album):
    timeline_index.invalidate_timeline_index()
    login()
    seen = []
    cursor = None
    for _ in range(500):
        data = _items(client, limit=1, **({"cursor": cursor} if cursor else {}))
        if not data["items"]:
            break
        assert data["count"] == 1
        seen.append(tuple(data["items"][0][k] for k in ("date", "space", "album", "file")))
        cursor = data["next_cursor"]
        if cursor is None:
            break
    # keine Duplikate, alles abgegrast, Reihenfolge stabil absteigend
    assert len(seen) == len(set(seen)) >= 2
    full = _items(client, limit=500)["items"]
    assert [tuple(i[k] for k in ("date", "space", "album", "file")) for i in full] == seen
    assert client.get("/api/timeline?cursor=%%%").status_code == 400


def test_timeline_invalidated_by_album_update(client, login, personal_album):
    login()
    url = f"/api/album/personal/{quote(personal_album)}"
    _items(client)  # Index aufbauen

    # p2 aus dem Album referenzieren wir ab jetzt nicht mehr
    data = client.get(url).json()
    album = {
        "version": "1.4", "meta": data["meta"],
        "elements": [{"id": "0001", "type": "photo", "file": "p1.jpg"}],
    }
    assert client.post(f"{url}/update", json=album).status_code == 200

    after = {i["file"]: i for i in _items(client)["items"] if i["album"] == personal_album}
    assert after["p1.jpg"]["referenced"] is True
    assert after["p2.jpg"]["referenced"] is False  # Datei bleibt, nur unkuratiert


def test_timeline_is_base_package(client, users_file):
    """Grundpaket (03.09.2026): Auch ein Konto OHNE Zusatzmodule sieht
    den Zeitstrahl — er ist die Grund-Blätteransicht."""
    _upsert_user("timo", "timo1234567", "viewer", ["stats"])
    r = client.post("/api/login", json={"username": "timo", "password": "timo1234567"})
    assert r.status_code == 200
    assert client.get("/api/timeline").status_code == 200


def test_timeline_filter_space_album_referenced(client, login, personal_album):
    """Additiv 08.09.2026: space/album/referenced fuer die Durchlauf-Ansicht."""
    from tests.conftest import _TMP
    base = _TMP / f"personal-{ADMIN[0]}"
    make_jpeg(base / "2034" / "2034-03-03_10-00-00.jpg")        # Durchlauf
    make_jpeg(base / personal_album / "lose.jpg")                # unzugeordnet im Album
    timeline_index.invalidate_timeline_index()
    login()

    unref = _items(client, space="personal", referenced="false")["items"]
    files = {(i["album"], i["file"]) for i in unref}
    assert ("2034", "2034-03-03_10-00-00.jpg") in files
    assert (personal_album, "lose.jpg") in files
    assert not any(i["referenced"] for i in unref)
    assert all(i["space"] == "personal" for i in unref)

    nur_r = _items(client, space="personal", album="2034")
    assert [i["file"] for i in nur_r["items"]] == ["2034-03-03_10-00-00.jpg"]
    assert nur_r["total"] == 1

    ref = _items(client, space="personal", album=personal_album, referenced="true")["items"]
    assert {i["file"] for i in ref} == {"p1.jpg", "p2.jpg"}

    r = client.get("/api/timeline?space=egal")
    assert r.status_code == 400


def test_timeline_folder_kind_und_filter(client, login, personal_album):
    """Ordnerart je Eintrag (08.09.2026): album / durchlauf / folder — und
    ein kopierter Ordner ohne album.json zaehlt NICHT als Durchlauf-Rest."""
    from tests.conftest import _TMP
    base = _TMP / f"personal-{ADMIN[0]}"
    make_jpeg(base / "2038" / "a.jpg")
    make_jpeg(base / "2038 - Kopiert" / "b.jpg")
    timeline_index.invalidate_timeline_index()
    login()
    alle = _items(client, space="personal", referenced="false")["items"]
    kinds = {(i["album"], i["file"]): i["folder"] for i in alle}
    assert kinds[("2038", "a.jpg")] == "durchlauf"
    assert kinds[("2038 - Kopiert", "b.jpg")] == "folder"
    ref = _items(client, space="personal", album=personal_album)["items"]
    assert ref and all(i["folder"] == "album" for i in ref)

    nur = _items(client, space="personal", referenced="false", folder="durchlauf,album")["items"]
    assert ("2038 - Kopiert", "b.jpg") not in {(i["album"], i["file"]) for i in nur}
    assert ("2038", "a.jpg") in {(i["album"], i["file"]) for i in nur}
    assert client.get("/api/timeline?folder=egal").status_code == 400


def test_timeline_zeigt_upload_und_loeschen_sofort(client, login, personal_album):
    """Die eigene Aenderung ist beim naechsten Abruf da — ohne dass der
    Test den Index von Hand verwirft (das tun die Routen selbst und nennen
    dabei ihren Ordner)."""
    from PIL import Image
    import io
    login()
    _items(client)                                   # Stand liegt vor
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 200, 30)).save(buf, "JPEG")
    fn = "2026-12-24_18-00-00.jpg"
    r = client.put(f"/api/album/personal/{quote(personal_album)}/file/{quote(fn)}",
                   content=buf.getvalue())
    assert r.status_code == 200, r.text

    mine = [i for i in _items(client)["items"] if i["album"] == personal_album]
    neu = next(i for i in mine if i["file"] == fn)
    assert neu["date"] == "2026-12-24T18:00:00"
    assert neu["referenced"] is False

    r = client.request("DELETE", f"/api/album/personal/{quote(personal_album)}/file",
                       json={"filename": fn})
    if r.status_code == 200:
        assert not any(i["file"] == fn for i in _items(client)["items"]
                       if i["album"] == personal_album)


def test_timeline_zeigt_bearbeitetes_foto_sofort(client, login, personal_album):
    """Drehen und Zuruecksetzen ersetzen die Datei an Ort und Stelle. Bis
    01.01.2027 verwarfen die beiden Editor-Routen den Zeitstrahl-Index
    nicht: Er zeigte bis zu fuenf Minuten die Vorschau von vorher."""
    from PIL import Image
    import io
    login()
    buf = io.BytesIO()
    Image.new("RGB", (16, 8), (200, 10, 30)).save(buf, "JPEG")
    fn = "2026-12-25_09-00-00.jpg"
    album = quote(personal_album)
    assert client.put(f"/api/album/personal/{album}/file/{quote(fn)}",
                      content=buf.getvalue()).status_code == 200

    def vorschau():
        return next(i for i in _items(client)["items"]
                    if i["album"] == personal_album and i["file"] == fn)["thumbnails"]

    vorher = vorschau()
    r = client.post(f"/api/photo/personal/{album}/{quote(fn)}/edit", json={"rotation": 90})
    assert r.status_code == 200, r.text
    gedreht = vorschau()
    assert gedreht != vorher, "der Zeitstrahl zeigt nach dem Drehen noch die alte Vorschau"

    r = client.request("DELETE", f"/api/photo/personal/{album}/{quote(fn)}/edit")
    assert r.status_code == 200, r.text
    assert vorschau() != gedreht, "der Zeitstrahl zeigt nach dem Zuruecksetzen noch das gedrehte Bild"


# ── Standmarke und ETag (01/2027) ──────────────────────────────────────

def _upload(client, album, fn):
    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, "JPEG")
    r = client.put(f"/api/album/personal/{quote(album)}/file/{quote(fn)}", content=buf.getvalue())
    assert r.status_code == 200, r.text


def test_standmarke_gilt_fuer_den_ganzen_zeitstrahl(client, login, personal_album):
    """Jede Seite eines Durchgangs nennt dieselbe Marke — sie steht fuer
    die ganze Abfrage, nicht fuer die Seite."""
    login()
    erste = client.get("/api/timeline?limit=1")
    assert erste.status_code == 200
    d = erste.json()
    assert d["stand"] and d["next_cursor"], "der Test braucht mindestens zwei Eintraege"
    zweite = client.get(f"/api/timeline?limit=1&cursor={d['next_cursor']}")
    assert zweite.json()["stand"] == d["stand"]
    # Der ETag dagegen gehoert zur Seite
    assert erste.headers["etag"] != zweite.headers["etag"]
    assert erste.headers["etag"].startswith('W/"' + d["stand"])
    assert erste.headers["cache-control"] == "private, no-cache"


def test_unveraenderter_zeitstrahl_antwortet_mit_304(client, login, personal_album):
    login()
    erste = client.get("/api/timeline?limit=500")
    etag = erste.headers["etag"]
    wieder = client.get("/api/timeline?limit=500", headers={"If-None-Match": etag})
    assert wieder.status_code == 304
    assert wieder.content == b""
    assert wieder.headers["etag"] == etag
    # Ohne die Angabe und mit einer fremden Marke kommt die Antwort ganz
    assert client.get("/api/timeline?limit=500").status_code == 200
    assert client.get("/api/timeline?limit=500",
                      headers={"If-None-Match": 'W/"gibtsnicht-00000000"'}).status_code == 200


def test_aenderung_auf_spaeterer_seite_aendert_die_marke_der_ersten(client, login, personal_album):
    """Darauf verlaesst sich die App: Ein 304 auf die erste Seite heisst,
    dass sich NIRGENDS etwas geaendert hat. Die neue Datei hier ist die
    aelteste von allen und steht damit auf der letzten Seite."""
    login()
    vorher = client.get("/api/timeline?limit=1")
    etag, stand, oben = vorher.headers["etag"], vorher.json()["stand"], vorher.json()["items"]

    _upload(client, personal_album, "1971-01-01_00-00-00.jpg")

    nachher = client.get("/api/timeline?limit=1", headers={"If-None-Match": etag})
    assert nachher.status_code == 200, "die erste Seite ist gleich geblieben, der Zeitstrahl nicht"
    assert nachher.json()["items"] == oben
    assert nachher.json()["stand"] != stand


def test_marke_folgt_album_json_und_bearbeitung(client, login, personal_album):
    """Nicht nur neue und geloeschte Dateien: auch ein gedrehtes Foto
    (andere Vorschau-Adresse) aendert die Marke."""
    login()
    fn = "2026-12-26_10-00-00.jpg"
    _upload(client, personal_album, fn)
    a = client.get("/api/timeline?limit=1").json()["stand"]
    r = client.post(f"/api/photo/personal/{quote(personal_album)}/{quote(fn)}/edit",
                    json={"rotation": 90})
    assert r.status_code == 200, r.text
    b = client.get("/api/timeline?limit=1").json()["stand"]
    assert a != b
    # ... und bleibt danach stehen
    assert client.get("/api/timeline?limit=1").json()["stand"] == b


def test_marke_wird_je_stand_einmal_gerechnet(client, login, personal_album, monkeypatch):
    """Die App holt 42 Seiten; die Pruefsumme ueber 20.000 Eintraege darf
    dabei nur einmal entstehen."""
    from routers import timeline
    login()
    client.get("/api/timeline?limit=1")              # Index steht
    laeufe = []
    echt = timeline._stand_of
    monkeypatch.setattr(timeline, "_stand_of", lambda rows: laeufe.append(1) or echt(rows))
    _upload(client, personal_album, "2026-12-27_10-00-00.jpg")   # neuer Stand
    cursor = None
    for _ in range(3):
        d = client.get("/api/timeline?limit=1" + (f"&cursor={cursor}" if cursor else "")).json()
        cursor = d["next_cursor"]
    assert len(laeufe) == 1
    # Ein anderer Filter ist eine andere Abfrage mit eigener Marke
    client.get("/api/timeline?limit=1&referenced=false")
    assert len(laeufe) == 2


def test_marke_haengt_an_der_server_version(client, login, personal_album, monkeypatch):
    from routers import timeline
    login()
    a = client.get("/api/timeline?limit=1").json()["stand"]
    monkeypatch.setattr(timeline, "_server_version", lambda: "9.9.9")
    timeline_index.invalidate_timeline_index()
    with timeline._merged_lock:
        timeline._MERGED.clear()
    assert client.get("/api/timeline?limit=1").json()["stand"] != a

