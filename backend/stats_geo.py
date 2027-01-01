"""
MPD Stats – reverse geocoding via Maptiler
My Photo Diary · v3.1

Change v3.1:
  - Permanent coordinate cache (mpd_geo_coord_cache.json)
    → never deleted, survives stats invalidations
    → on known coordinates: 0 Maptiler API calls
    → only genuinely new GPS points trigger API calls
"""

import json
import logging
import math
import time
import urllib.request
from pathlib import Path
from datetime import datetime

logger = logging.getLogger(__name__)

GEO_CACHE_FILE   = "mpd_stats_geo.json"
COORD_CACHE_FILE = "mpd_geo_coord_cache.json"   # permanent – never delete!
CACHE_SUBDIR     = ".mpd_cache"
from config import MAPTILER_KEY
from core.exif import ist_ort


def _geo_cache_path(photo_base: Path) -> Path:
    cache_dir = photo_base / CACHE_SUBDIR
    cache_dir.mkdir(exist_ok=True)
    return cache_dir / GEO_CACHE_FILE


def _coord_cache_path(photo_base: Path) -> Path:
    cache_dir = photo_base / CACHE_SUBDIR
    cache_dir.mkdir(exist_ok=True)
    return cache_dir / COORD_CACHE_FILE

_COUNTRY_NAMES = {
    "DE": "Deutschland", "AT": "Österreich", "CH": "Schweiz",
    "IT": "Italien", "ES": "Spanien", "FR": "Frankreich",
    "NL": "Niederlande", "BE": "Belgien", "GR": "Griechenland",
    "HR": "Kroatien", "PT": "Portugal", "GB": "Großbritannien",
    "DK": "Dänemark", "SE": "Schweden", "NO": "Norwegen",
    "PL": "Polen", "CZ": "Tschechien", "HU": "Ungarn",
    "TR": "Türkei", "US": "USA", "TH": "Thailand",
    "EG": "Ägypten", "MA": "Marokko", "TN": "Tunesien",
    "SI": "Slowenien", "SK": "Slowakei", "RO": "Rumänien",
    "BG": "Bulgarien", "RS": "Serbien", "ME": "Montenegro",
    "BA": "Bosnien", "CY": "Zypern", "MT": "Malta",
    "LU": "Luxemburg", "IS": "Island", "FI": "Finnland",
    "EE": "Estland", "LV": "Lettland", "LT": "Litauen",
    "UA": "Ukraine", "RU": "Russland", "JP": "Japan",
    "CN": "China", "IN": "Indien", "AU": "Australien",
    "NZ": "Neuseeland", "CA": "Kanada", "MX": "Mexiko",
    "BR": "Brasilien", "AR": "Argentinien", "CU": "Kuba",
    "SV": "El Salvador", "MC": "Monaco", "AD": "Andorra",
    "SM": "San Marino", "LI": "Liechtenstein",
}

# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------

def _distance_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))


def cluster_points(points: list, radius_km: float = 5.0) -> list:
    remaining = list(points)
    clusters  = []
    while remaining:
        seed    = remaining.pop(0)
        cluster = {"lat": seed["lat"], "lon": seed["lon"], "count": seed.get("count", 1), "members": [seed]}
        new_remaining = []
        for p in remaining:
            if _distance_km(cluster["lat"], cluster["lon"], p["lat"], p["lon"]) <= radius_km:
                cluster["count"] += p.get("count", 1)
                cluster["members"].append(p)
                lats = [m["lat"] for m in cluster["members"]]
                lons = [m["lon"] for m in cluster["members"]]
                cluster["lat"] = sum(lats) / len(lats)
                cluster["lon"] = sum(lons) / len(lons)
            else:
                new_remaining.append(p)
        remaining = new_remaining
        clusters.append(cluster)
    return clusters


# ---------------------------------------------------------------------------
# Maptiler reverse geocoding – country_code only
# ---------------------------------------------------------------------------

def _reverse_geocode(lat: float, lon: float) -> dict:
    url = f"https://api.maptiler.com/geocoding/{lon},{lat}.json?key={MAPTILER_KEY}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MPD-Stats/3.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())

        for f in data.get("features", []):
            cc = f.get("properties", {}).get("country_code", "")
            if cc:
                cc = cc.upper()
                return {
                    "country"     : _COUNTRY_NAMES.get(cc, cc),
                    "country_code": cc,
                }
        return {"country": "", "country_code": ""}
    except Exception as e:
        logger.debug(f"Maptiler error ({lat},{lon}): {e}")
        return {"country": "", "country_code": ""}


# ---------------------------------------------------------------------------
# Permanent coordinate cache (survives stats invalidations)
# ---------------------------------------------------------------------------

def _coord_key(lat: float, lon: float) -> str:
    """
    Cache key: rounded to 1 decimal place (~11 km grid).
    More than sufficient for country geocoding, maximizes cache hit rate.
    """
    return f"{round(lat, 1)},{round(lon, 1)}"


def _load_coord_cache(photo_base: Path) -> dict:
    """Loads the permanent coordinate cache. Returns empty dict on error."""
    p = _coord_cache_path(photo_base)
    if not p.exists():
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Coord cache read error: {e}")
        return {}


def _save_coord_cache(photo_base: Path, cache: dict):
    """Saves the permanent coordinate cache atomically."""
    import os, tempfile
    p = _coord_cache_path(photo_base)
    try:
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".geo_coord_tmp.", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)
        logger.debug(f"Coord cache saved: {len(cache)} entries")
    except Exception as e:
        logger.warning(f"Coord cache write error: {e}")
        try:
            os.unlink(tmp)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Main function
# ---------------------------------------------------------------------------

def run_geocoding(photo_base: Path, progress_callback=None) -> dict:
    geo_cache_path = _geo_cache_path(photo_base)

    from stats_scanner import STATS_CACHE_FILE
    album_dirs = sorted([
        d for d in photo_base.iterdir()
        if d.is_dir() and (d / "album.json").exists()
    ])

    point_map = {}
    for album_dir in album_dirs:
        cache_file = album_dir / STATS_CACHE_FILE
        if not cache_file.exists():
            continue
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                album_cache = json.load(f)
        except Exception:
            continue
        for photo in album_cache.get("photos", []):
            if not photo.get("has_gps"):
                continue
            lat = photo.get("lat")
            lon = photo.get("lon")
            if lat is None or lon is None or not ist_ort(lat, lon):
                continue
            key = f"{round(lat,2)},{round(lon,2)}"
            if key not in point_map:
                point_map[key] = {"lat": round(lat,2), "lon": round(lon,2), "count": 0}
            point_map[key]["count"] += 1

    points = list(point_map.values())
    logger.info(f"GPS: {len(points)} unique points")

    if not points:
        # Auch der Leerfall braucht Version UND inventory: ohne inventory
        # gilt der Cache sofort wieder als veraltet, und ein Space ohne
        # GPS-Fotos wuerde bei jedem Aufruf neu durchgerechnet.
        geo_data = {
            "version": "3.2", "generated_at": datetime.now().isoformat(),
            "inventory": _inventory_snapshot(photo_base),
            "total_gps_photos": 0, "cluster_count": 0,
            "country_counts": {}, "country_codes": {}, "map_points": [],
        }
        with open(geo_cache_path, "w", encoding="utf-8") as f:
            json.dump(geo_data, f, ensure_ascii=False, separators=(",", ":"))
        return geo_data

    clusters = cluster_points(points, radius_km=5.0)
    logger.info(f"GPS: {len(clusters)} clusters")

    # ── Load permanent coordinate cache ────────────────────────────────────
    coord_cache   = _load_coord_cache(photo_base)
    cache_hits    = 0
    cache_misses  = 0

    country_counts  = {}
    country_codes   = {}
    geocoded_points = []

    for i, cluster in enumerate(clusters):
        if progress_callback:
            progress_callback(i + 1, len(clusters))

        key = _coord_key(cluster["lat"], cluster["lon"])

        if key in coord_cache:
            # Cache hit: no Maptiler call
            geo = coord_cache[key]
            cache_hits += 1
            logger.debug(f"Coord cache hit: {key} → {geo.get('country', '?')}")
        else:
            # Cache miss: call Maptiler + cache
            geo = _reverse_geocode(cluster["lat"], cluster["lon"])
            coord_cache[key] = geo
            cache_misses += 1
            # Throttle to ~4 req/s (was 0.12s = ~8/s, which triggered Maptiler
            # abuse-detection on burst). 0.25s leaves comfortable headroom.
            time.sleep(0.25)

        country = geo.get("country", "")
        code    = geo.get("country_code", "")
        count   = cluster["count"]

        if country:
            country_counts[country] = country_counts.get(country, 0) + count
            if code:
                country_codes[country] = code

        geocoded_points.append({
            "lat"    : round(cluster["lat"], 3),
            "lon"    : round(cluster["lon"], 3),
            "count"  : count,
            "country": country,
        })

    # Persist coord cache (only when new entries were added)
    if cache_misses > 0:
        _save_coord_cache(photo_base, coord_cache)

    logger.info(
        f"Geocoding: {cache_hits} cache hits, {cache_misses} API calls, "
        f"{len(country_counts)} countries"
    )

    geo_data = {
        "version"         : "3.2",
        "generated_at"    : datetime.now().isoformat(),
        # Fotobestand zum Zeitpunkt des Laufs. Geo rechnet aus den
        # Stufe-1-Caches der Alben, also ist derselbe Bestand das richtige
        # Signal wie bei der Fotostatistik.
        "inventory"       : _inventory_snapshot(photo_base),
        "total_gps_photos": sum(p["count"] for p in points),
        "cluster_count"   : len(clusters),
        "country_counts"  : dict(sorted(country_counts.items(), key=lambda x: -x[1])),
        "country_codes"   : country_codes,
        "map_points"      : geocoded_points,
    }

    with open(geo_cache_path, "w", encoding="utf-8") as f:
        json.dump(geo_data, f, ensure_ascii=False, separators=(",", ":"))

    logger.info(f"Geo cache: {len(clusters)} points, {len(country_counts)} countries")
    return geo_data


def _inventory_snapshot(photo_base: Path) -> dict:
    """Fotobestand je Album, im selben Format wie im globalen Statistik-Cache."""
    from stats_scanner import album_inventory
    try:
        dirs = sorted(
            d for d in photo_base.iterdir()
            if d.is_dir() and (d / "album.json").exists()
        )
    except OSError:
        return {}
    return {d.name: list(album_inventory(d)) for d in dirs}


def geo_cache_valid(photo_base: Path) -> bool:
    """Ist der Geo-Cache noch aktuell?

    Frueher wurde nur geprueft, ob die Datei existiert; `invalidate_geo_cache`
    gab es zwar, wurde aber nirgends aufgerufen. Damit froren die Karten- und
    Laenderzahlen nach dem ersten Lauf ein. Ein Cache ohne `inventory` stammt
    aus dieser Zeit und gilt als veraltet."""
    p = _geo_cache_path(photo_base)
    if not p.exists():
        return False
    try:
        with open(p, "r", encoding="utf-8") as f:
            stored = json.load(f).get("inventory")
    except Exception:
        return False
    if not isinstance(stored, dict):
        return False
    current = _inventory_snapshot(photo_base)
    if set(stored) != set(current):
        return False
    return all(list(stored.get(k) or []) == v for k, v in current.items())


def load_geo_cache(photo_base: Path):
    p = _geo_cache_path(photo_base)
    if not p.exists():
        return None
    if not geo_cache_valid(photo_base):
        logger.info("Geo-Cache veraltet (%s) — Neuberechnung noetig", photo_base.name)
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def invalidate_geo_cache(photo_base: Path):
    p = _geo_cache_path(photo_base)
    if p.exists():
        p.unlink()
        logger.info(f"Geo cache deleted: {photo_base.name}")


# NOTE: the old sync wrapper get_geo_stats() was removed — the router now
# checks the cache itself and triggers run_geocoding as a background task.
# Keeping it would tempt callers to re-introduce the sync-block-the-worker
# pattern that triggered Maptiler abuse-detection in the first place.


# ── Ereignisse aus dem Kern (core/events, 09.09.2026) ────────────────────
# photo_edit.py rief invalidate_geo_cache(base) frueher direkt — ein
# Kern-Modul, das ein bezahltes Modul importiert. Jetzt meldet der Kern
# photo_meta_changed(base=…), und der Geo-Cache reagiert hier.
from core import events as _events  # noqa: E402


def _on_photo_meta_changed(base=None, **_):
    if base is not None:
        invalidate_geo_cache(Path(base))


_events.subscribe("photo_meta_changed", _on_photo_meta_changed)
