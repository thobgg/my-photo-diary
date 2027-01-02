"""PUT /api/album/{space}/{album}/file/{filename} — Upload für die
Kamera-Funktion der nativen App (additiv 09/2026)."""
import io
from urllib.parse import quote

from PIL import Image

from tests.conftest import VIEWER


def _jpeg_bytes(color=(120, 60, 30)):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, "JPEG")
    return buf.getvalue()


def _put(client, album, filename, data=None, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"/api/album/personal/{quote(album)}/file/{quote(filename)}"
    return client.put(url + (f"?{q}" if q else ""), content=data or _jpeg_bytes())


def test_upload_requires_auth(client, personal_album):
    client.cookies.clear()  # personal_album-Fixture hat eingeloggt
    assert _put(client, personal_album, "2026-09-02_10-00-00.jpg").status_code == 401


def test_upload_into_existing_album_folder(client, login, personal_album):
    login()
    r = _put(client, personal_album, "2026-09-02_10-00-00.jpg")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["size"] > 0 and body["type"] == "photo"
    assert body["element"] is None
    assert "?size=sm" in body["thumbnails"]["sm"]  # + &v=<cachekey>

    # Datei liegt real da und taucht in der Timeline als unkuratiert auf
    r = client.get("/api/timeline?limit=500")
    item = next(i for i in r.json()["items"]
                if i["album"] == personal_album and i["file"] == "2026-09-02_10-00-00.jpg")
    assert item["referenced"] is False
    assert item["date_source"] == "filename"

    # Duplikat → 409
    assert _put(client, personal_album, "2026-09-02_10-00-00.jpg").status_code == 409


def test_upload_add_to_album(client, login, personal_album):
    login()
    r = _put(client, personal_album, "2026-09-02_11-00-00.jpg", add_to_album="true")
    assert r.status_code == 200, r.text
    elem = r.json()["element"]
    assert elem["type"] == "photo" and elem["file"] == "2026-09-02_11-00-00.jpg"

    album = client.get(f"/api/album/personal/{quote(personal_album)}").json()
    files = [e.get("file") for e in album["elements"]]
    assert "2026-09-02_11-00-00.jpg" in files

    # In der Timeline jetzt referenziert
    r = client.get("/api/timeline?limit=500")
    item = next(i for i in r.json()["items"]
                if i["album"] == personal_album and i["file"] == "2026-09-02_11-00-00.jpg")
    assert item["referenced"] is True


def test_upload_creates_inbox_folder(client, login, personal_album):
    """Eingangsordner-Fall: Ordner ohne album.json wird angelegt;
    add_to_album dorthin ist ein 400."""
    login()
    r = _put(client, "2026 - Kamera", "2026-09-02_12-00-00.jpg")
    assert r.status_code == 200, r.text
    assert _put(client, "2026 - Kamera", "2026-09-02_12-30-00.jpg",
                add_to_album="true").status_code == 400


def test_upload_rejects_bad_names_and_types(client, login, personal_album):
    login()
    assert _put(client, personal_album, "notiz.txt").status_code == 415
    assert _put(client, personal_album, ".versteckt.jpg").status_code == 400
    assert _put(client, personal_album, 'boese".jpg').status_code == 400
    assert _put(client, "a..b", "a.jpg").status_code == 400
    r = client.put(f"/api/album/personal/{quote(personal_album)}/file/leer.jpg", content=b"")
    assert r.status_code == 400


def test_upload_viewer_darf_in_den_eigenen_bereich(client, login):
    """Seit 06.09.2026 (Betrachter-Reparatur): Der eigene Bereich gehoert
    dem Konto — auch einem `viewer`. Vorher war er dort nur Zuschauer und
    sein persoenlicher Bereich damit unbenutzbar."""
    login(VIEWER[0], VIEWER[1])
    assert _put(client, "Egal", "2026-09-02_13-00-00.jpg").status_code == 200


def test_upload_viewer_nicht_in_den_familienbestand(client, login):
    """Im Gemeinsamen bleibt er Zuschauer."""
    from urllib.parse import quote
    login(VIEWER[0], VIEWER[1])
    r = client.put(f"/api/album/shared/{quote('Egal')}/file/"
                   f"{quote('2026-09-02_13-30-00.jpg')}", content=_jpeg_bytes())
    assert r.status_code == 403


# --- Ablegen ohne Überschreiben, mit Durchschreiben (02.01.2027) -----------

def test_place_exclusive_ersetzt_nie(tmp_path):
    """Der Kern: ein belegter Name bleibt, wie er ist."""
    import pytest
    from routers.album_files import _place_exclusive
    dest = tmp_path / "a.jpg"
    dest.write_bytes(b"erster")
    tmp = tmp_path / ".upload_tmp.x.jpg"
    tmp.write_bytes(b"zweiter")
    with pytest.raises(FileExistsError):
        _place_exclusive(str(tmp), dest)
    assert dest.read_bytes() == b"erster"
    assert tmp.exists()  # der Aufrufer räumt sie weg

    frei = tmp_path / "b.jpg"
    _place_exclusive(str(tmp), frei)
    assert frei.read_bytes() == b"zweiter" and not tmp.exists()


def test_place_exclusive_ohne_harte_links(tmp_path, monkeypatch):
    """Dateisystem ohne harte Links: derselbe Vertrag über O_EXCL."""
    import errno
    import os
    import pytest
    from routers import album_files

    def kein_link(src, dst, **kw):
        raise OSError(errno.EPERM, "keine harten Links")
    monkeypatch.setattr(album_files.os, "link", kein_link)

    tmp = tmp_path / ".upload_tmp.x.jpg"
    tmp.write_bytes(b"neu")
    frei = tmp_path / "b.jpg"
    album_files._place_exclusive(str(tmp), frei)
    assert frei.read_bytes() == b"neu" and not tmp.exists()

    tmp.write_bytes(b"zweiter")
    with pytest.raises(FileExistsError):
        album_files._place_exclusive(str(tmp), frei)
    assert frei.read_bytes() == b"neu"
    assert os.path.exists(tmp)


def test_upload_name_waehrend_der_uebertragung_belegt(client, login, personal_album,
                                                      monkeypatch):
    """Zwei Uploads desselben Namens: Der zweite kommt durch die Prüfung
    „Name frei?", während der erste noch nicht abgelegt ist. Früher
    ersetzte er ihn (Log 07.09.2026). Jetzt: 409, die erste Datei bleibt,
    keine Zwischendatei bleibt liegen. Der erste Upload wird hier
    nachgestellt, indem die Datei im Moment des Durchschreibens erscheint."""
    import os
    from pathlib import Path
    from routers import album_files

    name = "2026-09-02_14-00-00.jpg"
    echtes_fsync = os.fsync
    gesehen = {}

    def fsync_und_erster_upload(fd):
        echtes_fsync(fd)
        if "ordner" not in gesehen:
            ordner = Path(os.readlink(f"/proc/self/fd/{fd}")).parent
            gesehen["ordner"] = ordner
            (ordner / name).write_bytes(b"erster Upload")
    monkeypatch.setattr(album_files.os, "fsync", fsync_und_erster_upload)

    login()
    r = _put(client, personal_album, name)
    assert r.status_code == 409, r.text
    ordner = gesehen["ordner"]
    assert (ordner / name).read_bytes() == b"erster Upload"
    assert not [p for p in ordner.iterdir() if p.name.startswith(".upload_tmp.")]


def test_upload_schreibt_vor_dem_ablegen_durch(client, login, personal_album, monkeypatch):
    """fsync auf die Zwischendatei, bevor der Zielname entsteht; danach
    fsync auf das Verzeichnis."""
    import os
    import stat
    from routers import album_files

    name = "2026-09-02_15-00-00.jpg"
    echtes_fsync = os.fsync
    ablauf = []

    def merken(fd):
        ziel = os.readlink(f"/proc/self/fd/{fd}")
        art = "ordner" if stat.S_ISDIR(os.fstat(fd).st_mode) else "datei"
        da = os.path.exists(os.path.join(ziel if art == "ordner" else os.path.dirname(ziel), name))
        ablauf.append((art, da))
        echtes_fsync(fd)
    monkeypatch.setattr(album_files.os, "fsync", merken)

    login()
    assert _put(client, personal_album, name).status_code == 200
    assert ablauf == [("datei", False), ("ordner", True)]


# --- Prüfsumme, Dubletten, Ausweichname (Stufe 2, 02.01.2027) ---------------

def _sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _put_sha(client, album, filename, data, sha=None, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"/api/album/personal/{quote(album)}/file/{quote(filename)}"
    return client.put(url + (f"?{q}" if q else ""), content=data,
                      headers={"X-MPD-SHA256": sha if sha is not None else _sha(data)})


def _ordner(personal_album):
    import config
    import json
    users = json.loads(config.USERS_JSON_PATH.read_text())["users"]
    from pathlib import Path
    return Path(users["tester"]["personal_path"]) / personal_album


def _namen(personal_album, stamm):
    return sorted(p.name for p in _ordner(personal_album).iterdir() if p.name.startswith(stamm))


def test_antwort_traegt_immer_die_pruefsumme(client, login, personal_album):
    login()
    data = _jpeg_bytes((1, 2, 3))
    # Ohne Kopf: wie bisher, nur mit sha256 in der Antwort.
    r = _put(client, personal_album, "2027-01-02_10-00-00.jpg", data)
    assert r.status_code == 200, r.text
    assert r.json()["sha256"] == _sha(data)
    assert r.json()["duplicate"] is False
    # Mit Kopf: gleiche Antwort, Großschreibung im Kopf stört nicht.
    data2 = _jpeg_bytes((3, 2, 1))
    r = _put_sha(client, personal_album, "2027-01-02_10-00-01.jpg", data2, sha=_sha(data2).upper())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sha256"] == _sha(data2) and body["filename"] == "2027-01-02_10-00-01.jpg"
    assert "renamed_from" not in body


def test_abweichende_pruefsumme_legt_nichts_ab(client, login, personal_album):
    login()
    data = _jpeg_bytes((9, 9, 9))
    r = _put_sha(client, personal_album, "2027-01-02_11-00-00.jpg", data, sha="0" * 64)
    assert r.status_code == 422, r.text
    assert _namen(personal_album, "2027-01-02_11-00-00") == []
    assert not [p for p in _ordner(personal_album).iterdir() if p.name.startswith(".upload_tmp.")]
    # Keine SHA-256 im Kopf: 400, ebenfalls nichts abgelegt.
    r = _put_sha(client, personal_album, "2027-01-02_11-00-00.jpg", data, sha="abc")
    assert r.status_code == 400
    assert _namen(personal_album, "2027-01-02_11-00-00") == []


def test_gleicher_inhalt_ist_eine_dublette_und_wird_nicht_geschrieben(client, login, personal_album):
    login()
    name = "2027-01-02_12-00-00.jpg"
    data = _jpeg_bytes((10, 20, 30))
    assert _put_sha(client, personal_album, name, data).status_code == 200
    vorher = (_ordner(personal_album) / name).stat().st_mtime_ns

    r = _put_sha(client, personal_album, name, data)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicate"] is True and body["filename"] == name
    assert body["element"] is None
    assert _namen(personal_album, "2027-01-02_12-00-00") == [name]
    assert (_ordner(personal_album) / name).stat().st_mtime_ns == vorher
    assert not [p for p in _ordner(personal_album).iterdir() if p.name.startswith(".upload_tmp.")]


def test_belegter_name_mit_anderem_inhalt_bekommt_den_ausweichnamen_vom_server(
        client, login, personal_album):
    """Auch mehr als sechs in derselben Sekunde (Serie): die App gab früher
    nach -6 auf."""
    login()
    name = "2027-01-02_13-00-00.jpg"
    def bild(i):   # verschiedene Maße: sicher verschiedene Bytes
        buf = io.BytesIO()
        Image.new("RGB", (4 + i, 4), (120, 60, 30)).save(buf, "JPEG")
        return buf.getvalue()
    bilder = [bild(i) for i in range(9)]
    assert len({_sha(b) for b in bilder}) == 9
    erhalten = []
    for b in bilder:
        r = _put_sha(client, personal_album, name, b)
        assert r.status_code == 200, r.text
        erhalten.append(r.json())
    assert erhalten[0]["filename"] == name and "renamed_from" not in erhalten[0]
    assert [e["filename"] for e in erhalten[1:]] == [
        f"2027-01-02_13-00-00-{n}.jpg" for n in range(2, 10)]
    assert all(e["renamed_from"] == name and e["duplicate"] is False for e in erhalten[1:])
    assert len(_namen(personal_album, "2027-01-02_13-00-00")) == 9

    # Dublette unter einem Ausweichnamen: der Server nennt genau diesen.
    r = _put_sha(client, personal_album, name, bilder[4])
    assert r.json()["duplicate"] is True
    assert r.json()["filename"] == "2027-01-02_13-00-00-5.jpg"
    assert len(_namen(personal_album, "2027-01-02_13-00-00")) == 9

    # Lücke in der Reihe (Datei einsortiert oder gelöscht): Dubletten
    # dahinter werden trotzdem gefunden, Neues füllt die Lücke.
    (_ordner(personal_album) / "2027-01-02_13-00-00-3.jpg").unlink()
    assert _put_sha(client, personal_album, name, bilder[8]).json()["duplicate"] is True
    r = _put_sha(client, personal_album, name, bild(20))
    assert r.json()["filename"] == "2027-01-02_13-00-00-3.jpg"


def test_ohne_kopf_bleibt_der_belegte_name_ein_409(client, login, personal_album):
    """Ältere Apps schicken keine Prüfsumme und zählen selbst weiter."""
    login()
    name = "2027-01-02_14-00-00.jpg"
    data = _jpeg_bytes((5, 5, 5))
    assert _put_sha(client, personal_album, name, data).status_code == 200
    assert _put(client, personal_album, name, data).status_code == 409
    assert _namen(personal_album, "2027-01-02_14-00-00") == [name]


def _check(client, album, filename, data, space="personal"):
    return client.post(f"/api/album/{space}/{quote(album)}/file-check",
                       json={"filename": filename, "sha256": _sha(data), "size": len(data)})


def test_vorabfrage_sagt_ob_der_inhalt_schon_da_liegt(client, login, personal_album):
    login()
    name = "2027-01-02_15-00-00.jpg"
    a, b = _jpeg_bytes((1, 1, 1)), _jpeg_bytes((2, 2, 2))
    # Ordner, den es nicht gibt: keine Dublette, und er wird nicht angelegt.
    import uuid
    neu = f"2031 - Gibt es nicht {uuid.uuid4().hex[:8]}"
    r = _check(client, neu, name, a)
    assert r.status_code == 200 and r.json() == {"duplicate": False, "filename": None}
    assert not (_ordner(neu)).exists()

    assert _check(client, personal_album, name, a).json()["duplicate"] is False
    assert _put_sha(client, personal_album, name, a).status_code == 200
    assert _put_sha(client, personal_album, name, b).json()["filename"] == "2027-01-02_15-00-00-2.jpg"

    assert _check(client, personal_album, name, a).json() == {"duplicate": True, "filename": name}
    assert _check(client, personal_album, name, b).json() == {
        "duplicate": True, "filename": "2027-01-02_15-00-00-2.jpg"}
    assert _check(client, personal_album, name, _jpeg_bytes((3, 3, 3))).json()["duplicate"] is False
    # Gleicher Inhalt unter fremdem Namen zählt nicht: verglichen wird nur
    # die Namensfamilie, es gibt keine Inhalts-Datenbank.
    assert _check(client, personal_album, "2027-01-02_15-59-59.jpg", a).json()["duplicate"] is False


def test_vorabfrage_prueft_rechte_und_eingaben(client, login, personal_album):
    a = _jpeg_bytes()
    client.cookies.clear()
    assert _check(client, personal_album, "a.jpg", a).status_code == 401
    login()
    assert _check(client, personal_album, "notiz.txt", a).status_code == 415
    assert _check(client, "a..b", "a.jpg", a).status_code == 400
    r = client.post(f"/api/album/personal/{quote(personal_album)}/file-check",
                    json={"filename": "a.jpg", "sha256": "kurz", "size": 5})
    assert r.status_code == 422
    login(VIEWER[0], VIEWER[1])
    assert _check(client, "Egal", "a.jpg", a, space="shared").status_code == 403


def test_zwei_gleiche_uploads_zugleich_ergeben_eine_datei(tmp_path):
    """Der zweite scheitert am belegten Namen, findet dort denselben
    Inhalt und meldet „schon da", statt -2 anzulegen."""
    from routers import album_files
    data = b"derselbe Inhalt"
    erster = tmp_path / ".upload_tmp.a.jpg"
    zweiter = tmp_path / ".upload_tmp.b.jpg"
    erster.write_bytes(data)
    zweiter.write_bytes(data)
    echt = album_files._find_same_content
    # Beide haben „nichts da" gesehen, bevor der andere ablegte.
    album_files._find_same_content = lambda *a, **k: None
    try:
        assert album_files._place_checked(str(erster), tmp_path, "x.jpg", _sha(data), len(data)) == ("x.jpg", False)
        assert album_files._place_checked(str(zweiter), tmp_path, "x.jpg", _sha(data), len(data)) == ("x.jpg", True)
    finally:
        album_files._find_same_content = echt
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.startswith(".")) == ["x.jpg"]
