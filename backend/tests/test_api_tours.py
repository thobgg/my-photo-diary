"""MPD Tours nach dem Umbau (privat/docs/specs/TOURS.md, 29.09.2026):
Touren liegen offen im Durchlauf-Ordner des Jahres oder im Albumordner,
/api/tours listet alle, Einfuegen verschiebt, Loeschen geht in den
Papierkorb und ist gesperrt, solange ein Album die Tour benutzt.

Alle GPX hier sind nachgebaut — im Stil der alten Exporte (<desc> mit
Distanz/Zeit/HR), von Huawei und Komoot (eigene Namespaces, Extensions)
und kaputt. Echte Touren kommen nicht in Tests."""
import json
import shutil
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest

import config
from tests.conftest import VIEWER


# ---------------------------------------------------------------------------
# GPX nachbauen
# ---------------------------------------------------------------------------

def _pts(n, step_deg=0.001, step_s=30, start=None, lat0=47.8, lon0=11.1):
    start = start or datetime(2024, 5, 1, 7, 0, tzinfo=timezone.utc)
    return [(lat0 + i * step_deg, lon0, start + timedelta(seconds=i * step_s)) for i in range(n)]


def _trkpts(points, prefix=""):
    return "".join(
        f'<{prefix}trkpt lat="{la:.6f}" lon="{lo:.6f}"><{prefix}ele>600</{prefix}ele>'
        f'<{prefix}time>{t.strftime("%Y-%m-%dT%H:%M:%SZ")}</{prefix}time></{prefix}trkpt>'
        for la, lo, t in points)


def gpx_huawei(points):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<gpx version="1.1" creator="Huawei Health" xmlns="http://www.topografix.com/GPX/1/1"'
            ' xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
            '<trk><name>Huawei Health</name><trkseg>' + _trkpts(points) + '</trkseg></trk></gpx>')


def gpx_komoot(points, name="Gardasee-Runde"):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<gpx:gpx version="1.1" creator="komoot" xmlns:gpx="http://www.topografix.com/GPX/1/1">'
            f'<gpx:metadata><gpx:name>{name}</gpx:name></gpx:metadata>'
            f'<gpx:trk><gpx:name>{name}</gpx:name><gpx:trkseg>' + _trkpts(points, "gpx:")
            + '</gpx:trkseg></gpx:trk></gpx:gpx>')


def gpx_alt(points):
    """Wie die alten eigenen Exporte: Werte stehen zusaetzlich im <desc>."""
    return ('<?xml version="1.0"?><gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
            '<trk><desc>Distanz: 12,3 km | Zeit: 1:02:03 | Ø HR: 131 | Max HR: 160</desc><trkseg>'
            + _trkpts(points) + '</trkseg></trk></gpx>')


def _shared():
    return config.PHOTO_PATH_SHARED


def _put(folder, name, text):
    d = _shared() / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")
    return d / name


def _album(name, elements=()):
    d = _shared() / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "album.json").write_text(json.dumps({
        "version": "1.4", "meta": {"title": name, "year": int(name[:4])},
        "elements": list(elements)}), encoding="utf-8")
    return d


def _find(tours, folder, filename):
    for t in tours:
        if t["folder"] == folder and t["filename"] == filename:
            return t
    return None


@pytest.fixture
def papierkorb():
    rec = _shared() / "#recycle"
    rec.mkdir(exist_ok=True)
    yield rec
    shutil.rmtree(rec, ignore_errors=True)


# ---------------------------------------------------------------------------
# Index: Werte aus den Trackpunkten, Namen, Stummel
# ---------------------------------------------------------------------------

def test_trackpunkte_huawei_komoot_und_alt(tmp_path):
    from core.tours_index import track_stats, stub_reason

    for maker in (gpx_huawei, gpx_komoot, gpx_alt):
        p = tmp_path / f"{maker.__name__}.gpx"
        p.write_text(maker(_pts(101)), encoding="utf-8")
        s = track_stats(p)
        assert s["readable"] and s["points"] == 101, maker.__name__
        # 100 Schritte a 0,001° Breite ≈ 11,1 km, 100 × 30 s = 50 min
        assert 11.0 < s["km"] < 11.3, (maker.__name__, s["km"])
        assert s["duration_s"] == 3000
        assert stub_reason(s) is None


def test_segmente_zaehlen_keine_luftlinie(tmp_path):
    """Pause mit ausgeschaltetem GPS: neues Segment, kein Sprung in der Strecke."""
    from core.tours_index import track_stats

    a = _pts(11)
    b = _pts(11, lat0=48.8)                         # 111 km weiter noerdlich
    text = ('<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>' + _trkpts(a)
            + '</trkseg><trkseg>' + _trkpts(b) + '</trkseg></trk></gpx>')
    p = tmp_path / "zwei.gpx"
    p.write_text(text, encoding="utf-8")
    assert track_stats(p)["km"] < 3


@pytest.mark.parametrize("text,grund", [
    (gpx_huawei(_pts(101))[:-40], "unlesbar"),              # abgebrochen
    (gpx_huawei([]), "punkte"),                             # leerer Track
    (gpx_huawei(_pts(10)), "punkte"),
    (gpx_huawei(_pts(40, step_deg=0.00001)), "strecke"),    # 40 Punkte, ~40 m
    (gpx_huawei(_pts(40, step_s=2)), "dauer"),              # 4,3 km in 78 s
])
def test_stummel(tmp_path, text, grund):
    from core.tours_index import track_stats, stub_reason

    p = tmp_path / "s.gpx"
    p.write_text(text, encoding="utf-8")
    assert stub_reason(track_stats(p)) == grund


def test_ohne_zeitstempel_kein_dauer_stummel(tmp_path):
    """Manche Exporte (geplante Routen) haben keine Zeiten — das allein
    macht keine Tour zum Stummel."""
    from core.tours_index import track_stats, stub_reason

    pts = "".join(f'<trkpt lat="{47.8 + i * 0.001}" lon="11.1"/>' for i in range(50))
    p = tmp_path / "route.gpx"
    p.write_text(f'<gpx><trk><trkseg>{pts}</trkseg></trk></gpx>', encoding="utf-8")
    s = track_stats(p)
    assert s["duration_s"] is None and stub_reason(s) is None


@pytest.mark.parametrize("name,erwartet", [
    ("2022-05-12_cycle.gpx",      ("2022-05-12", "cycle", None)),
    ("2022-05-12_cycle_1.gpx",    ("2022-05-12", "cycle", None)),
    ("2024-05-01.gpx",            ("2024-05-01", "", None)),
    ("2024-05-01_1.gpx",          ("2024-05-01", "", None)),
    ("2024-05-01_Gardasee.gpx",   ("2024-05-01", "", "Gardasee")),
    ("komoot-8812734.gpx",        ("", "", "komoot-8812734")),
])
def test_namen(name, erwartet):
    from core.tours_index import parse_name
    assert parse_name(name) == erwartet


# ---------------------------------------------------------------------------
# API: Liste
# ---------------------------------------------------------------------------

def test_liste_ueber_alle_ordner(client, login):
    login()
    _put("2041", "2041-03-01_walk.gpx", gpx_alt(_pts(60)))
    _put("tours", "2041-02-01_cycle.gpx", gpx_huawei(_pts(60)))
    alb = _album("2041 - Liste", [{"id": "0001", "type": "tour", "file": "2041-04-01.gpx"}])
    (alb / "2041-04-01.gpx").write_text(gpx_komoot(_pts(60)), encoding="utf-8")

    r = client.get("/api/tours")
    assert r.status_code == 200, r.text
    tours = r.json()["tours"]

    offen = _find(tours, "2041", "2041-03-01_walk.gpx")
    assert offen["kind"] == "durchlauf" and offen["used_in"] == []
    assert offen["hr_avg"] == "131"                 # aus dem <desc> der alten Exporte
    assert offen["label"] == "🚶 Wanderung"

    alt = _find(tours, "tours", "2041-02-01_cycle.gpx")
    assert alt["kind"] == "tours"

    # App-Vertrag (TourListEntry in mpd-app): label und sport immer Text,
    # nie null — sonst scheitert dort das Einlesen der ganzen Liste.
    for t in tours:
        assert isinstance(t["label"], str) and isinstance(t["sport"], str), t["filename"]
    assert offen["sport"] == "walk"

    drin = _find(tours, "2041 - Liste", "2041-04-01.gpx")
    assert drin["kind"] == "album"
    assert [u["album"] for u in drin["used_in"]] == ["2041 - Liste"]

    # neueste zuerst
    daten = [t["date"] for t in tours if t["date"].startswith("2041")]
    assert daten == sorted(daten, reverse=True)


def test_label_ist_titel_wenn_kein_sport(client, login):
    """Die App zeigt `label` als Namen — ein Komoot-Titel darf dort nicht
    verschwinden, nur weil er keine Sportart ist."""
    login()
    _put("2040", "2040-01-09_Entlang der Gose.gpx", gpx_komoot(_pts(60)))
    _put("2040", "2040-01-10.gpx", gpx_huawei(_pts(60)))
    tours = client.get("/api/tours").json()["tours"]
    t = _find(tours, "2040", "2040-01-09_Entlang der Gose.gpx")
    assert t["label"] == "Entlang der Gose" and t["title"] == "Entlang der Gose" and t["sport"] == ""
    assert _find(tours, "2040", "2040-01-10.gpx")["label"] == ""


def test_alter_gpx_pfad_findet_die_tour_auch_nach_dem_umzug(client, login):
    """Die App laedt die Karte ueber /api/tours/{name}. Nach dem Umzug liegt
    in tours/ nichts mehr — der alte Pfad muss die Tour trotzdem finden."""
    login()
    _put("2039", "2039-03-03_run.gpx", gpx_huawei(_pts(40)))
    r = client.get("/api/tours/2039-03-03_run.gpx")
    assert r.status_code == 200 and "Huawei" in r.text
    assert client.get("/api/tours/gibtsnicht.gpx").status_code == 404
    assert client.get("/api/tours/album.json").status_code == 400


def test_cache_liegt_auf_der_platte(client, login):
    """Ohne Datei zahlte man das Lesen aller GPX nach jedem Neustart erneut."""
    from core import tours_index
    login()
    _put("2038", "2038-01-01.gpx", gpx_huawei(_pts(40)))
    client.get("/api/tours")
    d = json.loads(tours_index._cache_file().read_text(encoding="utf-8"))
    assert any(k.startswith("2038-01-01.gpx|") for k in d["entries"])


def test_liste_viewer_darf_lesen(client, login):
    login(*VIEWER[:2])
    assert client.get("/api/tours").status_code == 200


def test_datei_ausliefern_und_pfade_gehaertet(client, login):
    login()
    _put("2042", "2042-01-01.gpx", gpx_huawei(_pts(30)))
    r = client.get("/api/tours/file/2042/2042-01-01.gpx")
    assert r.status_code == 200 and "Huawei" in r.text
    assert client.get("/api/tours/file/2042/nicht-da.gpx").status_code == 404
    assert client.get("/api/tours/file/2042/album.json").status_code == 400
    assert client.get(f"/api/tours/file/{quote('..')}/x.gpx").status_code in (400, 404)
    assert client.get("/api/tours/file/.hidden/x.gpx").status_code == 400


def test_symlink_aus_dem_bestand_heraus_wird_abgewiesen(client, login, tmp_path):
    login()
    fremd = tmp_path / "fremd.gpx"
    fremd.write_text(gpx_huawei(_pts(30)), encoding="utf-8")
    d = _shared() / "2043"
    d.mkdir(parents=True, exist_ok=True)
    (d / "link.gpx").symlink_to(fremd)
    assert client.get("/api/tours/file/2043/link.gpx").status_code == 400


# ---------------------------------------------------------------------------
# API: Einfuegen
# ---------------------------------------------------------------------------

def test_einfuegen_verschiebt_aus_dem_durchlauf(client, login):
    login()
    src = _put("2044", "2044-06-01.gpx", gpx_huawei(_pts(60)))
    alb = _album("2044 - Urlaub")

    r = client.post("/api/tours/place", json={
        "folder": "2044", "filename": "2044-06-01.gpx", "album": "2044 - Urlaub", "append": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["action"] == "moved" and d["file"] == "2044-06-01.gpx" and d["source_album"] is None
    assert not src.exists() and (alb / "2044-06-01.gpx").is_file()

    elems = json.loads((alb / "album.json").read_text(encoding="utf-8"))["elements"]
    assert elems == [{"id": "0001", "type": "tour", "file": "2044-06-01.gpx"}]

    t = _find(client.get("/api/tours").json()["tours"], "2044 - Urlaub", "2044-06-01.gpx")
    assert [u["album"] for u in t["used_in"]] == ["2044 - Urlaub"]


def test_zweites_album_verweist_statt_zu_kopieren(client, login):
    """TOURS.md §4.3: eine Datei, zwei Alben — per source_album."""
    login()
    a = _album("2045 - Erstes", [{"id": "0001", "type": "tour", "file": "2045-07-01.gpx"}])
    (a / "2045-07-01.gpx").write_text(gpx_huawei(_pts(60)), encoding="utf-8")
    b = _album("2045 - Zweites")

    r = client.post("/api/tours/place", json={
        "folder": "2045 - Erstes", "filename": "2045-07-01.gpx",
        "album": "2045 - Zweites", "append": True})
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "reference" and r.json()["source_album"] == "2045 - Erstes"
    assert not (b / "2045-07-01.gpx").exists()
    assert (a / "2045-07-01.gpx").is_file()
    elems = json.loads((b / "album.json").read_text(encoding="utf-8"))["elements"]
    assert elems[0]["source_album"] == "2045 - Erstes"

    t = _find(client.get("/api/tours").json()["tours"], "2045 - Erstes", "2045-07-01.gpx")
    assert sorted(u["album"] for u in t["used_in"]) == ["2045 - Erstes", "2045 - Zweites"]

    # Die Auslieferung im zweiten Album folgt source_album
    r = client.get(f"/api/gpx/shared/{quote('2045 - Erstes')}/2045-07-01.gpx")
    assert r.status_code == 200


def test_einfuegen_kollision_dublette_und_anderer_inhalt(client, login, papierkorb):
    login()
    alb = _album("2046 - Kollision")
    (alb / "2046-01-01.gpx").write_text(gpx_huawei(_pts(60)), encoding="utf-8")

    # gleicher Inhalt: die vorhandene wird benutzt, die offene ist Dublette
    src = _put("2046", "2046-01-01.gpx", gpx_huawei(_pts(60)))
    r = client.post("/api/tours/place", json={
        "folder": "2046", "filename": "2046-01-01.gpx", "album": "2046 - Kollision"})
    assert r.status_code == 200 and r.json()["action"] == "duplicate"
    assert not src.exists()
    assert (papierkorb / "2046" / "2046-01-01.gpx").is_file()

    # anderer Inhalt (Partner): _1
    _put("2046", "2046-01-01.gpx", gpx_huawei(_pts(60, lon0=11.2)))
    r = client.post("/api/tours/place", json={
        "folder": "2046", "filename": "2046-01-01.gpx", "album": "2046 - Kollision"})
    assert r.status_code == 200 and r.json()["file"] == "2046-01-01_1.gpx"
    assert (alb / "2046-01-01_1.gpx").is_file()


def test_einfuegen_rechte(client, login):
    _put("2047", "2047-01-01.gpx", gpx_huawei(_pts(30)))
    _album("2047 - Rechte")
    login(*VIEWER[:2])
    r = client.post("/api/tours/place", json={
        "folder": "2047", "filename": "2047-01-01.gpx", "album": "2047 - Rechte"})
    assert r.status_code == 403
    assert (_shared() / "2047" / "2047-01-01.gpx").is_file()


def test_alter_copy_endpunkt_bleibt_benutzbar(client, login):
    """Aeltere App-Staende kennen nur /copy mit Dateinamen."""
    login()
    _put("tours", "2048-02-02_run.gpx", gpx_huawei(_pts(60)))
    alb = _album("2048 - Alt")
    r = client.post("/api/tours/copy", json={"filename": "2048-02-02_run.gpx", "album": "2048 - Alt"})
    assert r.status_code == 200, r.text
    assert r.json()["dest"] == "2048-02-02_run.gpx"
    assert (alb / "2048-02-02_run.gpx").is_file()
    # nochmal: schon da → 409, wie frueher
    r = client.post("/api/tours/copy", json={"filename": "2048-02-02_run.gpx", "album": "2048 - Alt"})
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# API: Loeschen
# ---------------------------------------------------------------------------

def test_loeschen_in_den_papierkorb(client, login, papierkorb):
    login()
    _put("2049", "2049-01-01.gpx", gpx_huawei(_pts(5)))
    r = client.delete("/api/tours/file/2049/2049-01-01.gpx")
    assert r.status_code == 200, r.text
    assert r.json()["recycled"] is True
    assert (papierkorb / "2049" / "2049-01-01.gpx").is_file()
    assert not (_shared() / "2049" / "2049-01-01.gpx").exists()


def test_loeschen_gesperrt_solange_ein_album_sie_benutzt(client, login, papierkorb):
    login()
    a = _album("2050 - Benutzt", [{"id": "0001", "type": "tour", "file": "2050-01-01.gpx"}])
    (a / "2050-01-01.gpx").write_text(gpx_huawei(_pts(60)), encoding="utf-8")
    _album("2050 - Verweist", [{"id": "0001", "type": "tour", "file": "2050-02-02.gpx",
                                "source_album": "2050 - Benutzt"}])
    (a / "2050-02-02.gpx").write_text(gpx_huawei(_pts(60)), encoding="utf-8")

    r = client.delete(f"/api/tours/file/{quote('2050 - Benutzt')}/2050-01-01.gpx")
    assert r.status_code == 409 and "2050 - Benutzt" in r.json()["detail"]
    # nur von einem ANDEREN Album per source_album benutzt — ebenfalls gesperrt
    r = client.delete(f"/api/tours/file/{quote('2050 - Benutzt')}/2050-02-02.gpx")
    assert r.status_code == 409 and "2050 - Verweist" in r.json()["detail"]
    assert (a / "2050-01-01.gpx").is_file() and (a / "2050-02-02.gpx").is_file()


def test_loeschen_nur_admin(client, login):
    _put("2051", "2051-01-01.gpx", gpx_huawei(_pts(5)))
    login(*VIEWER[:2])
    assert client.delete("/api/tours/file/2051/2051-01-01.gpx").status_code == 403
    assert (_shared() / "2051" / "2051-01-01.gpx").is_file()
