"""Phase 4: Aufenthalts-/Wege-Erkennung aus künstlichen OwnTracks-Punkten.
Szenario: 30 min stehen bei A, 20 min Fahrt (10 km) nach B, 30 min stehen
bei B. Nominatim wird gemockt."""
import base64
import uuid


from core import trails_derive, trails_store
from tests.conftest import ADMIN


def _synthetic_day(t0):
    pts = []
    # A: 30 min, jede Minute, ±5 m Zittern
    for i in range(31):
        pts.append({"tst": t0 + i * 60, "lat": 20.0 + (i % 3) * 0.00003, "lon": 30.0, "acc": 8})
    # Fahrt: 20 min, 0.5 km pro Minute nach Norden (≈ 30 km/h)
    for i in range(1, 21):
        pts.append({"tst": t0 + 1800 + i * 60, "lat": 20.0 + i * 0.0045, "lon": 30.0, "acc": 6})
    # B: 30 min
    for i in range(31):
        pts.append({"tst": t0 + 3000 + i * 60, "lat": 20.09 + (i % 2) * 0.00002, "lon": 30.0, "acc": 9})
    # ein Ausreißer mit schlechter Genauigkeit wird ignoriert
    pts.append({"tst": t0 + 3100, "lat": 21.0, "lon": 31.0, "acc": 900})
    return sorted(pts, key=lambda p: p["tst"])


def test_detect_pure():
    t0 = 1_780_000_000
    res = trails_derive.detect(_synthetic_day(t0))
    assert len(res["visits"]) == 2
    a, b = res["visits"]
    assert a["start_ts"] == t0 and a["end_ts"] == t0 + 1800
    assert b["start_ts"] == t0 + 3000 and abs(b["lat"] - 20.09) < 0.001
    assert len(res["activities"]) == 1
    act = res["activities"][0]
    assert act["type"] == "IN_VEHICLE" and 9500 < act["distance_m"] < 10500
    assert act["start_ts"] == t0 + 1800 and act["end_ts"] == t0 + 3000

    # Zu kurzer Aufenthalt (5 min) ist kein Besuch
    short = [{"tst": t0 + i * 60, "lat": 20.0, "lon": 30.0, "acc": 5} for i in range(5)]
    assert trails_derive.detect(short)["visits"] == []


def test_derive_range_and_pending(monkeypatch):
    user = "derivetester"
    t0 = 1_780_000_000
    trails_store.insert_points(user, [{"source": "owntracks", "device": "d", "raw": {}, **p}
                                      for p in _synthetic_day(t0)])
    calls = []

    def fake_reverse(lat, lon, *a, **k):
        calls.append((round(lat, 2), round(lon, 2)))
        return "Teststadt"
    import geo_reverse
    monkeypatch.setattr(geo_reverse, "reverse_city", fake_reverse)

    res = trails_derive.derive_range(user, t0 - 10, t0 + 5000)
    assert res["visits"] == 2 and res["activities"] == 1
    v = trails_store.query_visits(user, t0, t0 + 5000)
    assert [x["place_name"] for x in v] == ["Teststadt", "Teststadt"]
    assert v[0]["source"] == "mpd" and v[0]["place_ref"] == "20.0,30.0"
    assert len(calls) == 2  # je Raster einmal geocodiert

    # Neuberechnung ersetzt statt verdoppelt; Orte bleiben gecacht
    res = trails_derive.derive_range(user, t0 - 10, t0 + 5000)
    assert res["removed"] == {"visits": 2, "activities": 1} and res["visits"] == 2
    assert len(calls) == 2
    assert trails_store.status(user)["visits"] == 2

    # Nachtjob: erster Lauf ab erstem Punkt, dann Marke gesetzt; Wiederholung ohne Neues → None
    trails_store.delete_derived(user, "mpd", 0, 2_000_000_000)
    r = trails_derive.derive_pending(user, now=t0 + 5000 + trails_derive.SETTLE_S)
    assert r and r["visits"] == 2
    assert trails_store.get_meta(user, "derived_until") == str(t0 + 5000)
    assert trails_derive.derive_pending(user, now=t0 + 5000 + trails_derive.SETTLE_S + 60) is None
    # Tag in der Tagesübersicht sichtbar
    assert trails_store.status(user)["activities"] == 1


def test_derive_endpoint(client, login, monkeypatch):
    import geo_reverse
    monkeypatch.setattr(geo_reverse, "reverse_city", lambda lat, lon, *a, **k: "Ort")
    login()
    t0 = 1_781_000_000
    dev = "der-" + uuid.uuid4().hex[:6]
    r = client.post("/api/trails/devices", json={"device_id": dev})
    token = r.json()["token"]
    anon = client.__class__(client.app)
    hdr = {"Authorization": "Basic " + base64.b64encode(f"{ADMIN[0]}:{token}".encode()).decode()}
    anon.post("/api/trails/ingest", headers=hdr,
              json=[{"_type": "location", **p} for p in _synthetic_day(t0)])
    r = client.post("/api/trails/derive", params={"from": t0 - 10, "to": t0 + 5000})
    assert r.status_code == 200, r.text
    assert r.json()["derived"] and r.json()["visits"] == 2
    d = client.get("/api/trails/day", params={"date": "2026-06-09"}).json()  # t0 = 2026-06-09 10:13 UTC
    assert any(v["source"] == "mpd" for v in d["visits"])
    assert client.post("/api/trails/derive", params={"from": 0, "to": 100 * 86400}).status_code == 400


def test_pending_starts_after_foreign_activity():
    """Umstiegstag: Dawarich hat noch Wege (aber keinen Besuch) bis kurz vor
    dem Stopp geliefert. Die eigene Ableitung darf erst danach beginnen,
    sonst stünden beide Sätze nebeneinander in der Tagesansicht."""
    user = "transitiontester"
    t0 = 1_781_000_000
    trails_store.insert_points(user, [{"source": "owntracks", "device": "d", "raw": {}, **p}
                                      for p in _synthetic_day(t0)])
    # Fremd-Weg deckt Aufenthalt A und die Fahrt ab, endet mitten in B
    trails_store.insert_activities(user, [{"source": "dawarich", "start_ts": t0,
                                           "end_ts": t0 + 3300, "raw": {}}])
    assert trails_store.last_foreign_visit_end(user) == t0 + 3300
    r = trails_derive.derive_pending(user, now=t0 + 5000 + trails_derive.SETTLE_S)
    # nur der Rest von B (25 min) bleibt → ein Besuch, kein Weg mehr
    assert r and r["visits"] == 1 and r["activities"] == 0
    v = trails_store.query_visits(user, t0, t0 + 5000)
    assert [x["source"] for x in v] == ["mpd"] and v[0]["start_ts"] >= t0 + 3300
