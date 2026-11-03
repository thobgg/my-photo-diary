"""MPD Trails Phase 1 (09/2026): OwnTracks-Ingest (Basic/Token-Auth),
Punkt-/Tagesabfragen, Geräte, Export, Nutzer-Isolation. Keine echten
Standortdaten — alles künstlich (Briefing: Daten verlassen die NAS nie)."""
import base64
import gzip
import json
import uuid

import config

from core import trails_store
from tests.conftest import ADMIN, VIEWER

# Ein fiktiver Punkt irgendwo im Atlantik.
T0 = 1_760_000_000  # 2025-10-09T08:53:20Z


def _basic(user, secret):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()}


def _zeilen(resp):
    """Archivdateien sind seit 14.09.2026 gepackt — der Endpunkt liefert sie
    unveraendert aus, der Leser packt aus."""
    roh = gzip.decompress(resp.content).decode("utf-8")
    return [json.loads(x) for x in roh.strip().split("\n")]


def _loc(tst, lat=30.0, lon=-40.0, **extra):
    m = {"_type": "location", "tst": tst, "lat": lat, "lon": lon,
         "acc": 7, "alt": 87, "batt": 46, "conn": "w", "tid": "3q", "m": 2}
    m.update(extra)
    return m


def _mk_device(client, login, device_id=None, user=ADMIN):
    login(user=user[0], pw=user[1])
    device_id = device_id or "dev-" + uuid.uuid4().hex[:6]
    r = client.post("/api/trails/devices", json={"device_id": device_id, "name": "Testhandy"})
    assert r.status_code == 200, r.text
    return device_id, r.json()["token"]


# ── Ingest ────────────────────────────────────────────────────────────────

def test_ingest_with_device_token_roundtrip(client, login):
    dev, token = _mk_device(client, login)
    anon = client.__class__(client.app)  # frischer Client ohne Session-Cookie
    r = anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic(ADMIN[0], token))
    assert r.status_code == 200, r.text
    assert r.json() == []  # OwnTracks verlangt ein Array
    assert "point=1" in r.headers["X-Trails-Result"]

    # Duplikat (gleicher tst, gleiches Gerät) wird ignoriert
    r = anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic(ADMIN[0], token))
    assert "dup=1" in r.headers["X-Trails-Result"]

    # Andere Nachrichtentypen landen in events, nie im Papierkorb
    r = anon.post("/api/trails/ingest", headers=_basic(ADMIN[0], token),
                  json={"_type": "transition", "tst": T0 + 5, "event": "enter", "desc": "Zuhause"})
    assert "event=1" in r.headers["X-Trails-Result"]

    # Ereignis doppelt → dup (Eindeutigkeitsschlüssel, Schema v2)
    r = anon.post("/api/trails/ingest", headers=_basic(ADMIN[0], token),
                  json={"_type": "transition", "tst": T0 + 5, "event": "enter", "desc": "Zuhause"})
    assert "dup=1" in r.headers["X-Trails-Result"]

    # Kaputtes: keine Koordinate → ignored, kein 500
    r = anon.post("/api/trails/ingest", json={"_type": "location", "tst": T0 + 9},
                  headers=_basic(ADMIN[0], token))
    assert r.status_code == 200 and "ignored=1" in r.headers["X-Trails-Result"]

    login()
    st = client.get("/api/trails/status").json()
    assert st["exists"] and st["points"] >= 1 and st["events"] >= 1
    assert any(d["device_id"] == dev and d["last_tst"] >= T0 for d in st["devices"])
    assert st["sources"].get("owntracks", 0) >= 1


def test_ingest_with_mpd_password_and_owntracks_headers(client, login):
    anon = client.__class__(client.app)
    hdr = _basic(ADMIN[0], ADMIN[1])
    hdr["X-Limit-D"] = "s25u"
    r = anon.post("/api/trails/ingest", json=_loc(T0 + 100), headers=hdr)
    assert r.status_code == 200, r.text
    # zweiter Aufruf trifft den Passwort-Cache (kein Argon2), gleiches Ergebnis
    r = anon.post("/api/trails/ingest", json=_loc(T0 + 101), headers=hdr)
    assert r.status_code == 200
    login()
    devs = {d["device_id"] for d in client.get("/api/trails/devices").json()["devices"]}
    assert "s25u" in devs


def test_ingest_batch_and_query_param_auth(client, login):
    dev, token = _mk_device(client, login)
    anon = client.__class__(client.app)
    batch = [_loc(T0 + 1000 + i * 10, lat=30 + i * 0.001) for i in range(20)]
    r = anon.post(f"/api/trails/ingest?user={ADMIN[0]}&token={token}&device={dev}", json=batch)
    assert r.status_code == 200, r.text
    assert "point=20" in r.headers["X-Trails-Result"]


def test_ingest_rejects_bad_credentials(client, login):
    anon = client.__class__(client.app)
    r = anon.post("/api/trails/ingest", json=_loc(T0))
    assert r.status_code == 401  # Middleware lässt durch, Endpunkt-Gate greift
    assert "WWW-Authenticate" in r.headers
    r = anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic(ADMIN[0], "falsch"))
    assert r.status_code == 401
    r = anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic("niemand", "x"))
    assert r.status_code == 401


def test_ingest_rate_limits_after_failures(client, login):
    anon = client.__class__(client.app)
    for _ in range(5):
        anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic(ADMIN[0], "falsch"))
    r = anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic(ADMIN[0], "falsch"))
    assert r.status_code == 429


# ── Abfragen ──────────────────────────────────────────────────────────────

def test_points_by_date_with_timezone_and_thinning(client, login):
    dev, token = _mk_device(client, login)
    anon = client.__class__(client.app)
    # 2025-10-09 23:30 UTC = 2025-10-10 01:30 MESZ (+120): gehört in
    # Lokalzeit zum 10., in UTC zum 9.
    late = 1_760_052_600
    pts = [_loc(late + i, lat=31.0 + i * 0.0001) for i in range(30)]
    anon.post("/api/trails/ingest", json=pts, headers=_basic(ADMIN[0], token))

    login()
    r = client.get("/api/trails/points", params={"date": "2025-10-10", "tz": 120})
    assert r.status_code == 200
    assert r.json()["total"] >= 30
    r = client.get("/api/trails/points", params={"date": "2025-10-09", "tz": 120,
                                                  "from": None})
    got = [p for p in r.json()["points"] if p["tst"] >= late]
    assert got == []  # in Lokalzeit liegt der Block am 10.

    # Ausdünnen: 30 → 5, Anfang und Ende bleiben
    r = client.get("/api/trails/points", params={"from": late, "to": late + 100, "thin": 5})
    d = r.json()
    assert d["thinned"] and len(d["points"]) == 5
    assert d["points"][0]["tst"] == late and d["points"][-1]["tst"] == late + 29
    assert d["total"] == 30

    # bbox filtert
    r = client.get("/api/trails/points", params={"from": late, "to": late + 100,
                                                  "bbox": "0,0,1,1"})
    assert r.json()["total"] == 0

    # raw=1 liefert die Originalnachricht
    r = client.get("/api/trails/points", params={"from": late, "to": late + 2, "raw": 1})
    assert r.json()["points"][0]["raw"]["tid"] == "3q"

    # Tageszähler
    r = client.get("/api/trails/days", params={"year": 2025, "month": 10, "tz": 120})
    assert r.json()["days"].get("2025-10-10", 0) >= 30


def test_points_validation(client, login):
    login()
    assert client.get("/api/trails/points").status_code == 400
    assert client.get("/api/trails/points", params={"from": 10, "to": 5}).status_code == 400
    assert client.get("/api/trails/points", params={"date": "gestern"}).status_code == 400
    assert client.get("/api/trails/points", params={"from": 0, "to": 500 * 86400}).status_code == 400
    assert client.get("/api/trails/days").status_code == 400


# ── Isolation, Geräte, Export ─────────────────────────────────────────────

def test_user_isolation_separate_files(client, login):
    dev, token = _mk_device(client, login)
    anon = client.__class__(client.app)
    anon.post("/api/trails/ingest", json=_loc(T0 + 5000), headers=_basic(ADMIN[0], token))

    # Viewer: eigene, leere Welt — und der Admin-Token öffnet sie nicht
    login(user=VIEWER[0], pw=VIEWER[1])
    r = client.get("/api/trails/points", params={"from": T0 + 4000, "to": T0 + 6000})
    assert r.json()["total"] == 0
    assert client.get("/api/trails/status").json()["exists"] is False
    r = anon.post("/api/trails/ingest", json=_loc(T0), headers=_basic(VIEWER[0], token))
    assert r.status_code == 401

    assert trails_store.db_path(ADMIN[0]).exists()
    assert trails_store.db_path(ADMIN[0]) != trails_store.db_path(VIEWER[0])


def test_device_lifecycle(client, login):
    dev, token = _mk_device(client, login)
    devs = client.get("/api/trails/devices").json()["devices"]
    me = next(d for d in devs if d["device_id"] == dev)
    assert me["has_token"] and me["name"] == "Testhandy"

    # Neu anlegen = Token erneuern, alter Token stirbt
    r = client.post("/api/trails/devices", json={"device_id": dev})
    token2 = r.json()["token"]
    anon = client.__class__(client.app)
    assert anon.post("/api/trails/ingest", json=_loc(T0 + 7000),
                     headers=_basic(ADMIN[0], token)).status_code == 401
    assert anon.post("/api/trails/ingest", json=_loc(T0 + 7000),
                     headers=_basic(ADMIN[0], token2)).status_code == 200

    assert client.delete(f"/api/trails/devices/{dev}").status_code == 200
    assert client.delete(f"/api/trails/devices/{dev}").status_code == 404
    assert anon.post("/api/trails/ingest", json=_loc(T0 + 7001),
                     headers=_basic(ADMIN[0], token2)).status_code == 401
    # Punkte des Geräts bleiben
    r = client.get("/api/trails/points", params={"from": T0 + 6999, "to": T0 + 7002})
    assert r.json()["total"] == 1

    assert client.post("/api/trails/devices", json={"device_id": "böse/../id"}).status_code == 400


def test_export_writes_monthly_jsonl(client, login):
    dev, token = _mk_device(client, login)
    anon = client.__class__(client.app)
    ts = 1_735_700_000  # 2025-01-01 03:33 UTC
    anon.post("/api/trails/ingest", json=[_loc(ts), _loc(ts + 1)], headers=_basic(ADMIN[0], token))
    anon.post("/api/trails/ingest", headers=_basic(ADMIN[0], token),
              json={"_type": "lwt", "tst": ts + 2})

    r = client.post("/api/trails/export")
    assert "2025-01" in r.json()["exported"]
    path = trails_store.export_dir(ADMIN[0]) / "2025-01.jsonl.gz"
    lines = [json.loads(l) for l in
             gzip.decompress(path.read_bytes()).decode("utf-8").splitlines()]
    kinds = {(l["kind"], l["tst"]) for l in lines}
    assert ("point", ts) in kinds and ("point", ts + 1) in kinds and ("event", ts + 2) in kinds
    pt = next(l for l in lines if l["tst"] == ts)
    assert pt["raw"]["acc"] == 7 and pt["source"] == "owntracks" and pt["device"] == dev

    # Zweiter Export ohne Änderung: nichts zu tun
    assert client.post("/api/trails/export").json()["exported"] == []


def test_legacy_gpx_listing_still_works(client, login):
    login()
    r = client.get("/api/trails")
    assert r.status_code == 200 and "trails" in r.json()
    assert client.get("/api/trails/nix.gpx").status_code == 404


# ── Phase 3: Tag, Besuche, Aktivitäten, Orte, Heatmap, Export ─────────────

def _seed_history(client, login, user=ADMIN):
    """Künstlicher Tag: 3 Punkte, 1 Besuch (mit Ort), 1 Aktivität."""
    login(user=user[0], pw=user[1])
    dev, token = _mk_device(client, login, device_id="hist", user=user)  # fest: Seeds sind idempotent
    day0 = 1_767_225_600  # 2026-01-01 00:00 UTC
    anon = client.__class__(client.app)
    anon.post("/api/trails/ingest", headers=_basic(user[0], token),
              json=[_loc(day0 + 3600 * h, lat=40 + h * 0.01, lon=-30) for h in (8, 9, 10)])
    trails_store.insert_places(user[0], [{"source": "dawarich", "ext_id": "7", "name": "Testort",
                                          "lat": 40.05, "lon": -30, "city": "T", "country": "TL"}])
    trails_store.insert_visits(user[0], [{"source": "dawarich", "start_ts": day0 + 3600 * 8,
                                          "end_ts": day0 + 3600 * 9, "lat": 40.05, "lon": -30,
                                          "place_ref": "7", "raw": {"x": 1}}])
    trails_store.insert_activities(user[0], [{"source": "google", "start_ts": day0 + 3600 * 9,
                                              "end_ts": day0 + 3600 * 10, "start_lat": 40.09,
                                              "start_lon": -30, "end_lat": 40.1, "end_lon": -30,
                                              "distance_m": 1234.5, "type": "WALKING", "raw": {}}])
    return day0


def test_day_visits_activities_places(client, login):
    day0 = _seed_history(client, login)
    r = client.get("/api/trails/day", params={"date": "2026-01-01"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["points_total"] == 3 and len(d["visits"]) == 1 and len(d["activities"]) == 1
    assert d["visits"][0]["place_name"] == "Testort" and d["visits"][0]["city"] == "T"
    assert d["activities"][0]["type"] == "WALKING" and d["activities"][0]["distance_m"] == 1234.5

    # Besuch berührt den Zeitraum (Überlappung, nicht nur Start im Fenster)
    r = client.get("/api/trails/visits", params={"from": day0 + 3600 * 8 + 1800, "to": day0 + 3600 * 12})
    assert len(r.json()["visits"]) == 1
    r = client.get("/api/trails/visits", params={"from": day0 + 3600 * 8 + 1800, "to": day0 + 3600 * 12, "raw": 1})
    assert r.json()["visits"][0]["raw"] == {"x": 1}

    r = client.get("/api/trails/places")
    p = r.json()["places"]
    assert p[0]["name"] == "Testort" and p[0]["n"] == 1 and p[0]["seconds"] == 3600
    assert client.get("/api/trails/places", params={"from": 5}).status_code == 400


def test_heatmap_and_export(client, login):
    day0 = _seed_history(client, login)
    r = client.get("/api/trails/heatmap", params={"year": 2026, "cell": 0.1})
    h = r.json()
    assert h["total"] >= 3 and all(len(c) == 3 for c in h["cells"])
    # Zellmittelpunkt liegt im Raster
    lat, lon, n = h["cells"][0]
    assert abs((lat / 0.1) % 1 - 0.5) < 1e-6
    r = client.get("/api/trails/heatmap", params={"from": day0, "to": day0 + 86400, "bbox": "0,0,1,1"})
    assert r.json()["total"] == 0

    r = client.get("/api/trails/export", params={"date": "2026-01-01", "format": "gpx"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/gpx+xml")
    assert r.text.count("<trkpt") == 3 and "<time>2026-01-01T08:00:00Z</time>" in r.text
    r = client.get("/api/trails/export", params={"date": "2026-01-01"})
    g = r.json()
    kinds = [f["properties"]["kind"] for f in g["features"]]
    assert kinds == ["track", "visit"] and len(g["features"][0]["geometry"]["coordinates"]) == 3
    assert g["features"][1]["properties"]["name"] == "Testort"
    assert client.get("/api/trails/export", params={"date": "2026-01-01", "format": "kml"}).status_code == 422


def test_phase3_isolation(client, login):
    _seed_history(client, login)
    login(user=VIEWER[0], pw=VIEWER[1])
    assert client.get("/api/trails/day", params={"date": "2026-01-01"}).json()["points_total"] == 0
    assert client.get("/api/trails/places").json()["places"] == []
    assert client.get("/api/trails/heatmap", params={"year": 2026}).json()["total"] == 0


# ---------------------------------------------------------------------------
# Quellenverwaltung: Import rückgängig, Umstieg aufräumen
# ---------------------------------------------------------------------------

def _two_source_store(user, src):
    """Altquelle `src` (importiert) und eigene Ableitung 'mpd' im selben
    Zeitraum — der Zustand nach einem Umstieg. Eigener Quellenname je Test,
    weil andere Tests im selben Speicher 'mpd'-Zeilen erzeugen."""
    trails_store.insert_points(user, [
        {"source": src, "device": "d", "tst": T0 + i * 60,
         "lat": 30.0, "lon": -40.0, "raw": {}} for i in range(5)])
    trails_store.insert_activities(user, [
        {"source": src, "start_ts": T0, "end_ts": T0 + 300, "raw": {}},
        {"source": src, "start_ts": T0 + 9000, "end_ts": T0 + 9300, "raw": {}}])
    trails_store.insert_visits(user, [
        {"source": "mpd", "start_ts": T0 + 9000, "end_ts": T0 + 9600, "raw": {}}])


def _by_source(client):
    return {s["source"]: s for s in client.get("/api/trails/sources").json()["sources"]}


def test_sources_overview_and_windowed_delete(client, login):
    user, src = ADMIN[0], "fremd-fenster"
    login()
    _two_source_store(user, src)

    r = client.get("/api/trails/sources")
    assert r.status_code == 200
    by = {s["source"]: s for s in r.json()["sources"]}
    assert by[src]["points"] == 5 and by[src]["activities"] == 2
    assert by[src]["first_ts"] == T0
    mpd_vorher = by["mpd"]["visits"]

    # Umstiegsfall: nur Abgeleitetes der Altquelle ab der Übergabe, Punkte bleiben
    r = client.post("/api/trails/sources/delete",
                    json={"source": src, "confirm": src,
                          "from": T0 + 8000, "to": T0 + 20000})
    assert r.status_code == 200 and r.json()["scope"] == "derived"
    assert r.json()["deleted"]["activities"] == 1
    by = _by_source(client)
    assert by[src]["activities"] == 1          # der frühe Weg bleibt
    assert by[src]["points"] == 5              # Rohpunkte unangetastet
    assert by["mpd"]["visits"] == mpd_vorher   # eigene Ableitung unangetastet


def test_source_delete_needs_confirm_and_full_delete(client, login):
    user, src = ADMIN[0], "fremd-ganz"
    login()
    _two_source_store(user, src)
    mpd_vorher = _by_source(client)["mpd"]["visits"]

    r = client.post("/api/trails/sources/delete",
                    json={"source": src, "confirm": "falsch"})
    assert r.status_code == 400

    r = client.post("/api/trails/sources/delete", json={"source": src, "confirm": src})
    assert r.status_code == 200 and r.json()["scope"] == "all"
    assert r.json()["deleted"]["points"] == 5
    by = _by_source(client)
    assert src not in by and by["mpd"]["visits"] == mpd_vorher


def test_sources_foreign_store_admin_only(client, login):
    login(user=VIEWER[0], pw=VIEWER[1])
    assert client.get(f"/api/trails/sources?user={ADMIN[0]}").status_code == 403
    r = client.post("/api/trails/sources/delete",
                    json={"source": "mpd", "confirm": "mpd", "user": ADMIN[0]})
    assert r.status_code == 403
    login()
    assert client.get(f"/api/trails/sources?user={VIEWER[0]}").status_code == 200
    assert client.get("/api/trails/sources?user=gibtsnicht").status_code == 404


# ---------------------------------------------------------------------------
# Mitnahme: Archiv herunterladen, Export ohne stille Obergrenze
# ---------------------------------------------------------------------------

T2 = 1_600_000_000  # 2020-09-13, ein Monat, den kein anderer Test anfasst
M2 = "2020-09"


def _archive_month(user, n=300):
    trails_store.insert_points(user, [
        {"source": "archivtest", "device": "d", "tst": T2 + i * 10,
         "lat": 10.0 + i * 0.0001, "lon": 20.0, "alt": 5, "raw": {"_type": "location"}}
        for i in range(n)])
    trails_store.insert_visits(user, [
        {"source": "mpd", "start_ts": T2 + 100, "end_ts": T2 + 900, "lat": 10.0,
         "lon": 20.0, "place_ref": "10.0,20.0", "place_name": "Archivstadt", "raw": {}}])
    return n


def test_archive_list_and_download(client, login):
    user = ADMIN[0]
    login()
    n = _archive_month(user)
    assert M2 in client.post("/api/trails/export").json()["exported"]

    r = client.get("/api/trails/archive")
    assert r.status_code == 200
    files = {f["name"]: f for f in r.json()["files"]}
    assert files[f"{M2}.jsonl.gz"]["kind"] == "raw"
    assert files[f"{M2}.jsonl.gz"]["month"] == M2
    assert files[f"{M2}.derived.jsonl.gz"]["kind"] == "derived"
    assert files["places.jsonl.gz"]["kind"] == "places"
    assert r.json()["bytes"] > 0

    # Rohdatei: eine Zeile je Punkt, Rohnachricht unverändert
    r = client.get(f"/api/trails/archive/{M2}.jsonl.gz")
    assert r.status_code == 200
    lines = _zeilen(r)
    assert len(lines) == n
    assert lines[0]["kind"] == "point" and lines[0]["raw"]["_type"] == "location"

    # Abgeleitetes und Orte liegen getrennt daneben
    d = _zeilen(client.get(f"/api/trails/archive/{M2}.derived.jsonl.gz"))
    assert any(x["kind"] == "visit" and x["place_name"] == "Archivstadt" for x in d)
    pl = _zeilen(client.get("/api/trails/archive/places.jsonl.gz"))
    assert all(x["kind"] == "place" for x in pl)

    assert client.get("/api/trails/archive/../../etc/passwd").status_code in (400, 404)
    assert client.get("/api/trails/archive/2019-01.jsonl.gz").status_code == 404


def test_archive_rebuild_covers_old_months(client, login):
    """Altbestand aus einem Import ist nie „geändert" — ohne ?all=1 bekäme
    er nie eine Datei mit Besuchen und Wegen."""
    user = ADMIN[0]
    login()
    alt = 1_300_000_000          # 2011-03-13
    trails_store.insert_visits(user, [
        {"source": "importtest", "start_ts": alt, "end_ts": alt + 600,
         "lat": 1.0, "lon": 2.0, "place_name": "Altstadt", "raw": {}}])
    client.post("/api/trails/export")          # nur vorgemerkte Monate
    namen = {f["name"] for f in client.get("/api/trails/archive").json()["files"]}
    assert "2011-03.derived.jsonl.gz" not in namen

    r = client.post("/api/trails/export?all=1")
    assert r.status_code == 200 and "2011-03" in r.json()["exported"]
    namen = {f["name"] for f in client.get("/api/trails/archive").json()["files"]}
    assert "2011-03.derived.jsonl.gz" in namen
    d = _zeilen(client.get("/api/trails/archive/2011-03.derived.jsonl.gz"))[0]
    assert d["kind"] == "visit" and d["place_name"] == "Altstadt"


def test_archive_zip(client, login):
    import io, zipfile
    user = ADMIN[0]
    login()
    _archive_month(user)
    client.post("/api/trails/export")

    r = client.get(f"/api/trails/archive.zip?from={M2}&to={M2}")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        names = [n.split("/")[-1] for n in z.namelist()]
        assert f"{M2}.jsonl.gz" in names and "places.jsonl.gz" in names
        assert z.read(z.namelist()[0])            # nicht leer
    assert client.get("/api/trails/archive.zip?from=2020").status_code == 400


def test_export_streams_without_silent_cap(client, login):
    user = ADMIN[0]
    login()
    n = _archive_month(user)
    a, b = T2 - 10, T2 + n * 10 + 10

    r = client.get(f"/api/trails/export?format=gpx&from={a}&to={b}")
    assert r.status_code == 200 and r.text.count("<trkpt") == n

    r = client.get(f"/api/trails/export?format=geojson&from={a}&to={b}")
    fc = json.loads(r.text)
    track = fc["features"][0]
    assert track["properties"]["points"] == n
    assert len(track["geometry"]["coordinates"]) == n
    assert any(f["properties"].get("name") == "Archivstadt" for f in fc["features"][1:])

    # thin greift weiterhin, aber als Ausdünnung, nicht als Abschneiden
    r = client.get(f"/api/trails/export?format=geojson&from={a}&to={b}&thin=50")
    assert 40 <= len(json.loads(r.text)["features"][0]["geometry"]["coordinates"]) <= 60


# ---------------------------------------------------------------------------
# Sicherungspunkt
# ---------------------------------------------------------------------------

def test_snapshot_roundtrip(client, login):
    import sqlite3 as _sq
    user = ADMIN[0]
    login()
    marke = T2 + 777_000
    trails_store.insert_points(user, [{"source": "snaptest", "device": "d",
                                       "tst": marke, "lat": 5.0, "lon": 6.0, "raw": {}}])

    r = client.post("/api/trails/snapshot")
    assert r.status_code == 200
    name, groesse = r.json()["name"], r.json()["bytes"]
    assert name.endswith(".sqlite") and groesse > 0

    assert name in {s["name"] for s in client.get("/api/trails/snapshots").json()["snapshots"]}

    # Die Kopie ist eine vollständige, lesbare Datenbank
    pfad = trails_store.snapshot_dir(user) / name
    con = _sq.connect(str(pfad))
    try:
        n = con.execute("SELECT COUNT(*) FROM points WHERE tst = ?", (marke,)).fetchone()[0]
    finally:
        con.close()
    assert n == 1

    r = client.get(f"/api/trails/snapshot/{name}")
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3"

    assert client.get("/api/trails/snapshot/../../etc/passwd").status_code in (400, 404)
    assert client.get("/api/trails/snapshot/tester-20200101-000000.sqlite").status_code == 404

    assert client.delete(f"/api/trails/snapshot/{name}").status_code == 200
    assert not pfad.exists()
    assert client.delete(f"/api/trails/snapshot/{name}").status_code == 404


def test_snapshot_foreign_store_admin_only(client, login):
    login(user=VIEWER[0], pw=VIEWER[1])
    assert client.post(f"/api/trails/snapshot?user={ADMIN[0]}").status_code == 403
    assert client.get(f"/api/trails/snapshots?user={ADMIN[0]}").status_code == 403


# ---------------------------------------------------------------------------
# Google-Zeitachse direkt einlesen
# ---------------------------------------------------------------------------

T3 = 1_500_000_000  # 2017-07-14, eigener Zeitraum für diese Tests


def _zeitachse(pfad):
    """Künstliche Zeitachse im Handy-Format — kein echter Standort."""
    def iso(ts):
        import datetime as _d
        return _d.datetime.fromtimestamp(ts, _d.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S.000+00:00")

    daten = {"semanticSegments": [
        {"startTime": iso(T3), "endTime": iso(T3 + 600),
         "startTimeTimezoneUtcOffsetMinutes": 120,
         "visit": {"hierarchyLevel": 0, "probability": 0.9,
                   "topCandidate": {"placeId": "PLACE_A", "semanticType": "HOME",
                                    "placeLocation": "geo:11.0,22.0"}}},
        # verschachtelter Besuch: gleiche Startzeit, eigene Quelle
        {"startTime": iso(T3), "endTime": iso(T3 + 300),
         "visit": {"hierarchyLevel": 1,
                   "topCandidate": {"placeId": "PLACE_B",
                                    "placeLocation": "geo:11.001,22.001"}}},
        {"startTime": iso(T3 + 900), "endTime": iso(T3 + 1500),
         "activity": {"distanceMeters": 4200,
                      "start": {"latLng": "11.0°, 22.0°"},
                      "end": {"latLng": "11.05°, 22.05°"},
                      "topCandidate": {"type": "IN_PASSENGER_VEHICLE",
                                       "probability": 0.8}}},
        # drei Pfadpunkte, zwei davon in derselben Sekunde
        {"startTime": iso(T3 + 1800), "endTime": iso(T3 + 2400),
         "timelinePath": [
             {"point": "geo:11.10,22.10", "time": iso(T3 + 1800)},
             {"point": "geo:11.11,22.11", "time": iso(T3 + 1800)},
             {"point": "geo:11.12,22.12", "time": iso(T3 + 1860)}]},
        {"startTime": iso(T3 + 3000), "endTime": iso(T3 + 9000),
         "timelineMemory": {"trip": {"distanceFromOriginKms": 300}}},
        {"startTime": iso(T3 + 9600), "endTime": iso(T3 + 9700),
         "irgendwasNeues": {"a": 1}},
    ]}
    pfad.write_text(json.dumps(daten), encoding="utf-8")
    return pfad


def test_timeline_dry_run_counts(client, login):
    login()
    _zeitachse(config.IMPORT_DIR / "Zeitachse-test.json")

    r = client.post("/api/trails/import/timeline",
                    json={"file": "Zeitachse-test.json", "dry": True})
    assert r.status_code == 200
    d = r.json()
    assert d["trocken"] is True
    assert d["gelesen"]["besuche_ebene0"] == 1
    assert d["gelesen"]["besuche_ebene1"] == 1
    assert d["gelesen"]["wege"] == 1
    assert d["gelesen"]["pfadpunkte"] == 3
    assert d["gelesen"]["reisen"] == 1
    assert d["gelesen"]["unbekannt"] == 1
    # Punkte: 2 Besuche + 2 Wegenden + 3 Pfad
    assert d["wuerde_schreiben"] == {"punkte": 7, "besuche": 2, "wege": 1, "segmente": 2}
    # nichts geschrieben
    assert trails_store.query_visits(ADMIN[0], T3, T3 + 100) == []


def test_timeline_import_writes_and_replaces(client, login):
    user = ADMIN[0]
    login()
    _zeitachse(config.IMPORT_DIR / "Zeitachse-test2.json")

    r = client.post("/api/trails/import/timeline",
                    json={"file": "Zeitachse-test2.json", "dry": False,
                          "replace": True, "confirm": "google"})
    assert r.status_code == 200
    assert r.json()["geschrieben"] == {"punkte": 7, "besuche": 2, "wege": 1, "segmente": 2}

    besuche = trails_store.query_visits(user, T3 - 10, T3 + 10)
    assert {v["source"] for v in besuche} == {"google", "google:h1"}
    assert {v["place_ref"] for v in besuche} == {"PLACE_A", "PLACE_B"}
    assert [v for v in besuche if v["source"] == "google"][0]["semantic"] == "HOME"

    # Pfadpunkte derselben Sekunde wurden verteilt, keiner fiel weg
    pkt = trails_store.query_points(user, T3 + 1700, T3 + 2000)["points"]
    assert len(pkt) == 3 and len({p["tst"] for p in pkt}) == 3

    # Reise liegt unverändert als Segment
    q = {s["source"]: s for s in trails_store.source_stats(user)}
    assert q["google"]["segments"] == 2

    # Zweiter Lauf ersetzt, verdoppelt nicht
    r = client.post("/api/trails/import/timeline",
                    json={"file": "Zeitachse-test2.json", "dry": False,
                          "replace": True, "confirm": "google"})
    assert r.json()["geschrieben"] == {"punkte": 7, "besuche": 2, "wege": 1, "segmente": 2}
    assert r.json()["geloescht"]["points"] == 7
    # 6 unter 'google', der verschachtelte Besuch unter 'google:h1'
    q = {s["source"]: s for s in trails_store.source_stats(user)}
    assert q["google"]["points"] == 6 and q["google"]["visits"] == 1
    assert q["google:h1"]["points"] == 1 and q["google:h1"]["visits"] == 1


def test_timeline_import_guards(client, login):
    login()
    _zeitachse(config.IMPORT_DIR / "Zeitachse-test3.json")

    # echter Lauf ohne Bestätigung
    assert client.post("/api/trails/import/timeline",
                       json={"file": "Zeitachse-test3.json", "dry": False}).status_code == 400
    # Ausbruch aus dem Einlieferungsordner
    assert client.post("/api/trails/import/timeline",
                       json={"file": "../../etc/passwd"}).status_code == 400
    assert client.post("/api/trails/import/timeline",
                       json={"file": "gibtsnicht.json"}).status_code == 404
    # keine Zeitachse
    (config.IMPORT_DIR / "fremd.json").write_text('{"foo": 1}', encoding="utf-8")
    assert client.post("/api/trails/import/timeline",
                       json={"file": "fremd.json"}).status_code == 400


def test_eigener_ortsname(client, login):
    """08.09.2026: PUT /api/trails/places/name — eigener Name gewinnt ueber
    OSM/Dawarich, gilt fuer alle Besuche am Ort, leer nimmt ihn zurueck;
    Orte ohne places-Zeile (mpd) bekommen eine."""
    day0 = _seed_history(client, login)
    r = client.put("/api/trails/places/name", json={"source": "dawarich", "place_ref": "7", "name": "  Zuhause "})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Zuhause" and r.json()["custom"] is True and r.json()["osm_name"] == "Testort"

    d = client.get("/api/trails/day", params={"date": "2026-01-01"}).json()
    assert d["visits"][0]["place_name"] == "Zuhause" and d["visits"][0]["custom"] is True
    p = client.get("/api/trails/places").json()["places"]
    assert p[0]["name"] == "Zuhause" and p[0]["custom"] is True

    # Zuruecknehmen → OSM-Name wieder da
    r = client.put("/api/trails/places/name", json={"source": "dawarich", "place_ref": "7", "name": ""})
    assert r.json()["custom"] is False and r.json()["name"] == "Testort"
    d = client.get("/api/trails/day", params={"date": "2026-01-01"}).json()
    assert d["visits"][0]["place_name"] == "Testort" and d["visits"][0]["custom"] is False

    # Ort ohne places-Zeile: Besuch der eigenen Erkennung mit Gitter-Kennung
    trails_store.insert_visits(ADMIN[0], [{"source": "mpd", "start_ts": day0 + 3600 * 12,
                                          "end_ts": day0 + 3600 * 13, "lat": 40.2, "lon": -30.1,
                                          "place_ref": "40.2,-30.1", "place_name": "Strasse 5", "raw": {}}])
    r = client.put("/api/trails/places/name", json={"source": "mpd", "place_ref": "40.2,-30.1", "name": "Buero"})
    assert r.status_code == 200, r.text
    assert r.json()["lat"] == 40.2
    d = client.get("/api/trails/day", params={"date": "2026-01-01"}).json()
    assert [v["place_name"] for v in d["visits"] if v["source"] == "mpd"] == ["Buero"]

    # Unbekannte Kennung
    assert client.put("/api/trails/places/name", json={"source": "mpd", "place_ref": "0,0", "name": "x"}).status_code == 404


def test_altbestand_wird_einmalig_gepackt(client, login):
    """Der Export schreibt nur geaenderte Monate. Ohne eigenen Lauf blieben
    Monate aus der Zeit vor dem 14.09.2026 fuer immer ungepackt — in der
    Ursprungsinstallation 126 Dateien aus zwoelf Jahren."""
    user = ADMIN[0]
    login()
    _archive_month(user)
    client.post("/api/trails/export")

    d = trails_store.export_dir(user)
    # Einen alten, ungepackten Monat von Hand hinlegen
    alt = d / "2013-07.jsonl"
    alt.write_text('{"kind":"point","tst":1373000000}\n', encoding="utf-8")
    assert alt.is_file()

    n = trails_store.compress_legacy_exports(user)
    assert n == 1
    assert not alt.exists(), "ungepacktes Original nicht entfernt"
    gepackt = d / "2013-07.jsonl.gz"
    assert gepackt.is_file()
    assert gzip.decompress(gepackt.read_bytes()).decode() == '{"kind":"point","tst":1373000000}\n'

    # Im Listing taucht der Monat normal auf
    namen = {f["name"]: f for f in client.get("/api/trails/archive").json()["files"]}
    assert namen["2013-07.jsonl.gz"]["month"] == "2013-07"
    assert namen["2013-07.jsonl.gz"]["kind"] == "raw"

    # Zweiter Lauf findet nichts mehr
    assert trails_store.compress_legacy_exports(user) == 0


def test_gepackt_ist_deutlich_kleiner(client, login):
    """Der Grund fuer die ganze Uebung: Zeilen-JSON aus Standortpunkten
    schrumpft erheblich — in der Ursprungsinstallation 318 MB Archiv statt rund 40."""
    user = ADMIN[0]
    login()
    n = _archive_month(user, n=300)
    client.post("/api/trails/export")

    gepackt = trails_store.export_dir(user) / f"{M2}.jsonl.gz"
    roh = gzip.decompress(gepackt.read_bytes())
    # >= statt ==: frühere Tests im selben Lauf legen eigene Punkte in denselben Monat
    assert len(roh.strip().split(b"\n")) >= n
    assert gepackt.stat().st_size * 3 < len(roh), \
        f"kaum Gewinn: {gepackt.stat().st_size} gepackt, {len(roh)} roh"
