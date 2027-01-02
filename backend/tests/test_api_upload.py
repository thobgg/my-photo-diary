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
    assert r.status_code == 200 and r.json() == {
        "duplicate": False, "filename": None, "album": None, "offset": 0}
    assert not (_ordner(neu)).exists()

    assert _check(client, personal_album, name, a).json()["duplicate"] is False
    assert _put_sha(client, personal_album, name, a).status_code == 200
    assert _put_sha(client, personal_album, name, b).json()["filename"] == "2027-01-02_15-00-00-2.jpg"

    assert _check(client, personal_album, name, a).json() == {
        "duplicate": True, "filename": name, "album": personal_album, "offset": 0}
    assert _check(client, personal_album, name, b).json() == {
        "duplicate": True, "filename": "2027-01-02_15-00-00-2.jpg", "album": personal_album, "offset": 0}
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


# --- Upload in Teilen, Dubletten über Ordnergrenzen (Stufe 3, 02.01.2027) ----

def _patch(client, album, filename, data, offset, total, sha, space="personal"):
    return client.patch(
        f"/api/album/{space}/{quote(album)}/file/{quote(filename)}", content=data,
        headers={"X-MPD-SHA256": sha, "Upload-Offset": str(offset), "Upload-Length": str(total),
                 "Content-Type": "application/offset+octet-stream"})


def _teile(personal_album):
    return sorted(p.name for p in _ordner(personal_album).iterdir()
                  if p.name.startswith(".upload_part."))


def _gross(n=300_000, seed=7):
    import random
    return random.Random(seed).randbytes(n)


def test_upload_in_teilen_wird_nach_abbruch_fortgesetzt(client, login, personal_album):
    login()
    name = "2027-01-03_10-00-00.mp4"
    data = _gross()
    sha = _sha(data)

    # Vorabfrage: nichts da, kein Teil begonnen.
    assert _check(client, personal_album, name, data).json() == {
        "duplicate": False, "filename": None, "album": None, "offset": 0}

    # Erster Teil kommt an, dann „bricht die Verbindung ab".
    r = _patch(client, personal_album, name, data[:100_000], 0, len(data), sha)
    assert r.status_code == 204, r.text
    assert r.headers["upload-offset"] == "100000"
    assert _teile(personal_album) == [f".upload_part.{sha}"]
    assert _namen(personal_album, "2027-01-03_10-00-00") == []      # noch keine Datei

    # Der Client fragt, wo der Server steht, und schickt den Rest.
    assert _check(client, personal_album, name, data).json()["offset"] == 100_000
    r = _patch(client, personal_album, name, data[100_000:], 100_000, len(data), sha)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["filename"] == name and body["sha256"] == sha and body["duplicate"] is False
    assert body["size"] == len(data) and body["type"] == "video"
    assert (_ordner(personal_album) / name).read_bytes() == data
    assert _teile(personal_album) == []
    assert _check(client, personal_album, name, data).json()["duplicate"] is True


def test_upload_in_teilen_in_einem_zug_und_mit_belegtem_namen(client, login, personal_album):
    login()
    name = "2027-01-03_11-00-00.mp4"
    a, b = _gross(seed=1), _gross(seed=2)
    r = _patch(client, personal_album, name, a, 0, len(a), _sha(a))
    assert r.status_code == 200 and r.json()["filename"] == name
    # Anderer Inhalt, gleicher Name: Ausweichname vom Server, wie beim PUT.
    r = _patch(client, personal_album, name, b, 0, len(b), _sha(b))
    assert r.status_code == 200, r.text
    assert r.json()["filename"] == "2027-01-03_11-00-00-2.mp4"
    assert r.json()["renamed_from"] == name
    # Gleicher Inhalt noch einmal: Dublette, nichts bleibt liegen.
    r = _patch(client, personal_album, name, a, 0, len(a), _sha(a))
    assert r.status_code == 200 and r.json()["duplicate"] is True and r.json()["filename"] == name
    assert _teile(personal_album) == []
    assert len(_namen(personal_album, "2027-01-03_11-00-00")) == 2


def test_falscher_stand_veraendert_nichts_und_nennt_den_richtigen(client, login, personal_album):
    login()
    name = "2027-01-03_12-00-00.mp4"
    data = _gross()
    sha = _sha(data)
    assert _patch(client, personal_album, name, data[:50_000], 0, len(data), sha).status_code == 204
    teil = _ordner(personal_album) / f".upload_part.{sha}"

    for falsch in (0, 40_000, 60_000):
        r = _patch(client, personal_album, name, data[falsch:], falsch, len(data), sha)
        assert r.status_code == 409, r.text
        assert r.headers["upload-offset"] == "50000"
        assert teil.stat().st_size == 50_000
    # Mit dem richtigen Stand geht es weiter.
    r = _patch(client, personal_album, name, data[50_000:], 50_000, len(data), sha)
    assert r.status_code == 200 and (_ordner(personal_album) / name).read_bytes() == data


def test_teile_mit_falscher_pruefsumme_werden_verworfen(client, login, personal_album):
    login()
    name = "2027-01-03_13-00-00.mp4"
    data = _gross()
    luege = "0" * 64
    assert _patch(client, personal_album, name, data[:100_000], 0, len(data), luege).status_code == 204
    r = _patch(client, personal_album, name, data[100_000:], 100_000, len(data), luege)
    assert r.status_code == 422, r.text
    assert _teile(personal_album) == [] and _namen(personal_album, "2027-01-03_13-00-00") == []
    # In einem Zug genauso.
    assert _patch(client, personal_album, name, data, 0, len(data), luege).status_code == 422
    assert _teile(personal_album) == [] and _namen(personal_album, "2027-01-03_13-00-00") == []


def test_teil_upload_prueft_koepfe_und_grenzen(client, login, personal_album):
    a = _gross(1000)
    sha = _sha(a)
    client.cookies.clear()
    assert _patch(client, personal_album, "a.mp4", a, 0, len(a), sha).status_code == 401
    login()
    assert _patch(client, personal_album, "a.mp4", a, 0, len(a), "kurz").status_code == 400
    assert _patch(client, personal_album, "a.txt", a, 0, len(a), sha).status_code == 415
    assert _patch(client, personal_album, "a.mp4", a, 2000, len(a), sha).status_code == 400   # Stand hinter dem Ende
    url = f"/api/album/personal/{quote(personal_album)}/file/a.mp4"
    assert client.patch(url, content=a, headers={"X-MPD-SHA256": sha}).status_code == 400     # Koepfe fehlen
    # Mehr Bytes als angekuendigt: abgelehnt, der Teil steht wieder am Anfang.
    r = _patch(client, personal_album, "a.mp4", a + b"zuviel", 0, len(a), sha)
    assert r.status_code == 400
    assert (_ordner(personal_album) / f".upload_part.{sha}").stat().st_size == 0
    assert _namen(personal_album, "a.") == []
    login(VIEWER[0], VIEWER[1])
    assert _patch(client, "Egal", "a.mp4", a, 0, len(a), sha, space="shared").status_code == 403


def test_zweiter_schreiber_am_selben_teil_wird_abgewiesen(client, login, personal_album):
    import fcntl
    import os
    login()
    data = _gross(1000)
    sha = _sha(data)
    teil = _ordner(personal_album) / f".upload_part.{sha}"
    fd = os.open(teil, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)      # jemand schreibt gerade
        r = _patch(client, personal_album, "b.mp4", data, 0, len(data), sha)
        assert r.status_code == 423, r.text
    finally:
        os.close(fd)
    assert _patch(client, personal_album, "b.mp4", data, 0, len(data), sha).status_code == 200


def test_einsortierte_datei_wird_in_anderem_ordner_wiedererkannt(client, login, personal_album):
    """Merkliste weg, Datei inzwischen im Album: die Vorabfrage findet sie
    ueber den Namen im Zeitstrahl und vergleicht den Inhalt."""
    import shutil
    import uuid
    from core.timeline_index import invalidate_timeline_index
    login()
    name = f"2027-01-04_10-00-00-{uuid.uuid4().hex[:6]}.jpg"
    a, b = _jpeg_bytes((11, 22, 33)), _jpeg_bytes((44, 55, 66))
    durchlauf = f"2033 Durchlauf {uuid.uuid4().hex[:6]}"
    assert _put_sha(client, durchlauf, name, a).status_code == 200

    # Einsortiert: die Datei zieht in das Album um, einmal unter ihrem
    # Namen, einmal (zweite Datei) unter dem Ausweichnamen des Einsortierens.
    ziel = _ordner(personal_album)
    shutil.move(str(_ordner(durchlauf) / name), str(ziel / name))
    stem, ext = name.rsplit(".", 1)
    (ziel / f"{stem}_1.{ext}").write_bytes(b)
    invalidate_timeline_index(_ordner(durchlauf), ziel)

    r = _check(client, durchlauf, name, a).json()
    assert r == {"duplicate": True, "filename": name, "album": personal_album, "offset": 0}
    r = _check(client, durchlauf, name, b).json()
    assert r["duplicate"] is True and r["filename"] == f"{stem}_1.{ext}" and r["album"] == personal_album
    # Gleicher Name, anderer Inhalt: keine Dublette.
    assert _check(client, durchlauf, name, _jpeg_bytes((7, 7, 7))).json()["duplicate"] is False
    # Gleicher Inhalt unter fremdem Namen zaehlt weiterhin nicht.
    assert _check(client, durchlauf, "2027-01-04_23-59-59.jpg", a).json()["duplicate"] is False
    shutil.rmtree(_ordner(durchlauf))


def test_aufraeumen_entfernt_nur_alte_teil_uploads(tmp_path):
    import os
    import time
    from core import retention
    album = tmp_path / "2027"
    album.mkdir()
    alt = album / (".upload_part." + "a" * 64)
    neu = album / (".upload_part." + "b" * 64)
    foto = album / "bild.jpg"
    for f in (alt, neu, foto):
        f.write_bytes(b"x" * 10)
    vor_zehn_tagen = time.time() - 10 * 86400
    os.utime(alt, (vor_zehn_tagen, vor_zehn_tagen))
    os.utime(foto, (vor_zehn_tagen, vor_zehn_tagen))

    r = retention.sweep_upload_parts([tmp_path], max_age_days=7)
    assert r == {"geloescht": 1, "bytes": 10}
    assert not alt.exists() and neu.exists() and foto.exists()


class _StummerAbruf:
    """Ein PATCH, dessen Verbindung nach den ersten Bytes verstummt, ohne
    dass der Server es merkt (WLAN weg)."""

    def __init__(self, sha, offset, total, teile, verstummt=False):
        self.headers = {"x-mpd-sha256": sha, "upload-offset": str(offset),
                        "upload-length": str(total)}
        self.cookies = {}
        self.query_params = {}
        self._teile, self._verstummt = teile, verstummt

    async def stream(self):
        import asyncio
        for t in self._teile:
            yield t
        if self._verstummt:
            await asyncio.Event().wait()


def _ohne_drumherum(monkeypatch, ordner):
    from routers import album_files as af
    monkeypatch.setattr(af, "require_session", lambda request: None)
    monkeypatch.setattr(af, "_upload_target", lambda *a, **k: ordner)
    monkeypatch.setattr(af, "_upload_done",
                        lambda request, space, album, album_dir, filename, final_name,
                        duplicate, size, sha256, *a: {"filename": final_name, "sha256": sha256})
    return af


def test_stumm_haengender_abruf_wird_vom_naechsten_abgeloest(tmp_path, monkeypatch):
    """Ohne das hielte der alte Abruf den Teil fest, bis das Betriebssystem
    die tote Verbindung aufgibt (Stunden), und das Fortsetzen scheiterte."""
    import asyncio
    af = _ohne_drumherum(monkeypatch, tmp_path)
    data = _gross(200_000)
    sha = _sha(data)
    teil = tmp_path / f".upload_part.{sha}"

    async def ablauf():
        alt = asyncio.ensure_future(af.upload_file_part(
            _StummerAbruf(sha, 0, len(data), [data[:50_000]], verstummt=True), "personal", "x", "v.mp4"))
        await asyncio.sleep(0.05)
        assert teil.stat().st_size == 50_000 and not alt.done()

        # Der neue Abruf loest den alten ab und setzt an dessen Stand fort.
        neu = await asyncio.wait_for(af.upload_file_part(
            _StummerAbruf(sha, 50_000, len(data), [data[50_000:]]), "personal", "x", "v.mp4"), 5)
        assert neu == {"filename": "v.mp4", "sha256": sha}
        # Der alte endet mit 409 und seinem Stand, statt ewig zu warten.
        try:
            await asyncio.wait_for(alt, 5)
            raise AssertionError("der alte Abruf haette mit 409 enden muessen")
        except af.HTTPException as e:
            assert e.status_code == 409 and e.headers["Upload-Offset"] == "50000"

    asyncio.run(ablauf())
    assert (tmp_path / "v.mp4").read_bytes() == data
    assert not teil.exists() and af._part_writers == {}


def test_vorabfrage_gibt_einen_haengenden_teil_frei(tmp_path, monkeypatch):
    import asyncio
    af = _ohne_drumherum(monkeypatch, tmp_path)
    data = _gross(100_000)
    sha = _sha(data)

    async def ablauf():
        alt = asyncio.ensure_future(af.upload_file_part(
            _StummerAbruf(sha, 0, len(data), [data[:30_000]], verstummt=True), "personal", "x", "w.mp4"))
        await asyncio.sleep(0.05)
        assert await af._release_part(af._part_path(tmp_path, sha), timeout=5) is True
        assert alt.done() and af._part_writers == {}
        assert af._part_offset(tmp_path, sha) == 30_000
        alt.exception()     # abgeholt

    asyncio.run(ablauf())
