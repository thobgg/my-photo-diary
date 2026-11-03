"""
core/trails_derive.py
MPD Trails — Aufenthalts- und Wege-Erkennung aus Rohpunkten (Phase 4, 09/2026).

Seit Dawarich aus ist, leitet niemand mehr Besuche und Wege aus den neuen
OwnTracks-Punkten ab. Das macht dieses Modul: klassische Stay-Point-
Erkennung (alle Punkte bleiben ≥ STAY_MIN_S innerhalb STAY_RADIUS_M um
einen Ankerpunkt → Besuch), dazwischen Wege mit Distanz und grobem
Verkehrsmittel aus der Durchschnittsgeschwindigkeit.

Ergebnisse landen als source 'mpd' in visits/activities — getrennt von
Googles und Dawarichs Ableitungen, jederzeit neu berechenbar (Rohpunkte
bleiben unangetastet). Ortsnamen kommen städteweise über geo_reverse
(Nominatim, gecacht, 1,1 s Ratenlimit) und werden in places (source 'mpd',
ext_id = 100-m-Rasterschlüssel) gemerkt.

Nachtjob: derive_all_pending() — je Nutzer ab meta 'derived_until' (mit
12 h Überlappung, damit ein Aufenthalt über Mitternacht nicht zerfällt)
bis jetzt minus 1 h (Nachzügler aus der OwnTracks-Warteschlange).
"""

import logging
import math
import time
from typing import Dict, List, Optional

from core import trails_store

logger = logging.getLogger(__name__)

STAY_RADIUS_M = 75.0     # OwnTracks-Genauigkeit zu Hause 5–15 m; 75 m tolerant
STAY_MIN_S = 600         # 10 min Verweildauer = Besuch
MOVE_MIN_M = 100.0       # kürzere Wege sind Rauschen
MAX_ACC_M = 150.0        # Punkte mit schlechterer Genauigkeit ignorieren
OVERLAP_S = 12 * 3600
SETTLE_S = 3600
DERIVED_SOURCES = ("owntracks", "overland", "gpx")   # nicht google (hat eigene)


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return math.hypot(x, y) * 6371000.0


def _mode(distance_m: float, seconds: int) -> str:
    v = distance_m / seconds if seconds > 0 else 0.0
    if v < 1.7:
        return "WALKING"          # < 6 km/h
    if v < 7.0:
        return "CYCLING"          # < 25 km/h
    return "IN_VEHICLE"


def _grid_key(lat: float, lon: float) -> str:
    return f"{round(lat, 3)},{round(lon, 3)}"


def _place_name(user: str, lat: float, lon: float) -> Optional[str]:
    """Name je 100-m-Raster aus places (source 'mpd'); sonst Nominatim."""
    key = _grid_key(lat, lon)
    cached = trails_store.get_place(user, "mpd", key)
    if cached is not None:
        return cached.get("name")
    name = None
    try:
        from geo_reverse import reverse_city
        name = reverse_city(lat, lon)
    except Exception as e:
        logger.debug("Trails reverse geocode fehlgeschlagen: %s", e)
    trails_store.insert_places(user, [{"source": "mpd", "ext_id": key, "name": name,
                                       "lat": lat, "lon": lon, "raw": {}}])
    return name


def detect(points: List[dict]) -> Dict[str, List[dict]]:
    """Reine Funktion: Punkte (aufsteigend nach tst, mit lat/lon/tst/acc)
    → {'visits': [...], 'activities': [...]} ohne Quelle/Namen."""
    pts = [p for p in points
           if p.get("lat") is not None and p.get("lon") is not None
           and (p.get("acc") is None or p["acc"] <= MAX_ACC_M)]
    visits: List[dict] = []
    n = len(pts)
    i = 0
    while i < n:
        anchor = pts[i]
        j = i + 1
        while j < n and _dist_m(anchor["lat"], anchor["lon"], pts[j]["lat"], pts[j]["lon"]) <= STAY_RADIUS_M:
            j += 1
        # Punkte i..j-1 liegen um den Anker; Ende = letzter Punkt im Radius
        last = pts[j - 1]
        if last["tst"] - anchor["tst"] >= STAY_MIN_S:
            seg = pts[i:j]
            visits.append({
                "start_ts": anchor["tst"], "end_ts": last["tst"],
                "lat": sum(p["lat"] for p in seg) / len(seg),
                "lon": sum(p["lon"] for p in seg) / len(seg),
                "n": len(seg),
            })
            i = j
        else:
            i += 1

    activities: List[dict] = []
    # Wege = Punkte zwischen zwei Besuchen (bzw. vor dem ersten / nach dem letzten)
    bounds = [(-1, None)] + [(v["start_ts"], v["end_ts"]) for v in visits] + [(None, -1)]
    for k in range(len(bounds) - 1):
        a = bounds[k][1]          # Ende des vorigen Besuchs (None = Anfang)
        b = bounds[k + 1][0]      # Start des nächsten Besuchs (None = Ende)
        seg = [p for p in pts if (a is None or p["tst"] >= a) and (b is None or p["tst"] <= b)]
        if len(seg) < 2:
            continue
        dist = 0.0
        for p, q in zip(seg, seg[1:]):
            dist += _dist_m(p["lat"], p["lon"], q["lat"], q["lon"])
        secs = seg[-1]["tst"] - seg[0]["tst"]
        if dist < MOVE_MIN_M or secs <= 0:
            continue
        activities.append({
            "start_ts": seg[0]["tst"], "end_ts": seg[-1]["tst"],
            "start_lat": seg[0]["lat"], "start_lon": seg[0]["lon"],
            "end_lat": seg[-1]["lat"], "end_lon": seg[-1]["lon"],
            "distance_m": round(dist, 1), "type": _mode(dist, secs), "n": len(seg),
        })
    return {"visits": visits, "activities": activities}


def derive_range(user: str, ts_from: int, ts_to: int, *, geocode: bool = True) -> Dict[str, int]:
    """Besuche/Wege für [ts_from, ts_to) neu ableiten (source 'mpd'):
    vorhandene 'mpd'-Ableitungen mit Start im Fenster werden ersetzt."""
    q = trails_store.query_points(user, ts_from, ts_to, limit=2_000_000)
    pts = [p for p in q["points"] if p["source"] in DERIVED_SOURCES or p["source"].startswith("gpx:")]
    res = detect(pts)
    removed = trails_store.delete_derived(user, "mpd", ts_from, ts_to)
    visits = []
    for v in res["visits"]:
        name = _place_name(user, v["lat"], v["lon"]) if geocode else None
        visits.append({"source": "mpd", "start_ts": v["start_ts"], "end_ts": v["end_ts"],
                       "lat": v["lat"], "lon": v["lon"],
                       "place_ref": _grid_key(v["lat"], v["lon"]), "place_name": name,
                       "semantic": None, "probability": None,
                       "raw": {"points": v["n"], "radius_m": STAY_RADIUS_M}})
    acts = [{"source": "mpd", **{k: a[k] for k in ("start_ts", "end_ts", "start_lat", "start_lon",
                                                    "end_lat", "end_lon", "distance_m", "type")},
             "probability": None, "raw": {"points": a["n"]}} for a in res["activities"]]
    nv = trails_store.insert_visits(user, visits)
    na = trails_store.insert_activities(user, acts)
    # Monate für den Export vormerken — sonst bliebe die Archivdatei mit den
    # abgeleiteten Zeilen auf dem Stand vor der Erkennung.
    trails_store.mark_months_dirty(user, ts_from, ts_to)
    logger.info("Trails derive %s [%d,%d): %d Punkte → %d Besuche, %d Wege (ersetzt %s)",
                user, ts_from, ts_to, len(pts), nv, na, removed)
    return {"points": len(pts), "visits": nv, "activities": na, "removed": removed}


def derive_pending(user: str, now: Optional[float] = None) -> Optional[Dict[str, int]]:
    """Nachtjob je Nutzer: ab meta 'derived_until' (minus Überlappung) bis
    jetzt minus SETTLE_S. Erster Lauf: ab dem ersten Punkt einer
    abgeleiteten Quelle nach der letzten Fremd-Ableitung (Dawarich)."""
    now = int(now or time.time())
    ts_to = now - SETTLE_S
    start = trails_store.get_meta(user, "derived_until")
    if start is None:
        first = trails_store.first_derivable_ts(user, DERIVED_SOURCES)
        if first is None:
            return None
        foreign_end = trails_store.last_foreign_visit_end(user)
        start_ts = max(first, foreign_end or 0)
    else:
        # Nichts Neues seit dem letzten Lauf → nichts tun (sonst Überlappung neu rechnen)
        if trails_store.query_points(user, int(start), ts_to, limit=1)["total"] == 0:
            return None
        start_ts = int(start) - OVERLAP_S
    if ts_to - start_ts < STAY_MIN_S:
        return None
    res = derive_range(user, start_ts, ts_to)
    trails_store.set_meta(user, "derived_until", str(ts_to))
    return res


def derive_all_pending() -> Dict[str, Dict[str, int]]:
    out = {}
    for user in trails_store.list_store_users():
        try:
            r = derive_pending(user)
            if r:
                out[user] = r
        except Exception as e:
            logger.warning("Trails derive für %s fehlgeschlagen: %s", user, e)
    return out
