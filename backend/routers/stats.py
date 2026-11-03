"""
routers/stats.py
My Photo Diary v2 – MPD Stats endpoints (session-based)

GET  /api/stats
GET  /api/stats/status
POST /api/stats/invalidate
GET  /api/stats/geo
GET  /stats
"""

import json
import logging
import time
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from config import PHOTO_PATH_SHARED, MAPTILER_KEY
from core.i18n import t as _t
from routers.deps import require_session, available_spaces, require_module
from stats_scanner import (
    run_full_scan,
    invalidate_album_cache,
    invalidate_global_cache,
    _global_cache_valid,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class InvalidateStatsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    space: str         = "all"
    album: str | None  = None

_FRONTEND = Path(__file__).parent.parent.parent / "frontend"


# ---------------------------------------------------------------------------
# Scan status
# ---------------------------------------------------------------------------

_stats_scan_state = {
    "shared"  : {"status": "idle", "progress": 0, "total": 0, "album": "", "error": ""},
    "personal": {"status": "idle", "progress": 0, "total": 0, "album": "", "error": ""},
}

# Separate state for geo-scan — runs independently of the photo-stats scan.
# Reason this exists: run_geocoding() previously ran sync inside the
# request handler and blocked a worker for minutes on cold cache, with
# burst-y Maptiler calls that triggered abuse-detection. Now it runs as a
# background task, the endpoint returns 202 while computing.
_geo_scan_state = {
    "shared"  : {"status": "idle", "progress": 0, "total": 0, "error": ""},
    "personal": {"status": "idle", "progress": 0, "total": 0, "error": ""},
}


def _run_geocoding_background_space(space: str, photo_base: Path):
    """Background runner for geocoding. Re-entrancy guarded by caller."""
    state = _geo_scan_state[space]
    state.update({"status": "scanning", "progress": 0, "total": 0, "error": ""})

    def _progress(idx: int, total: int):
        state.update({"progress": idx, "total": total})

    try:
        from stats_geo import run_geocoding
        run_geocoding(photo_base, progress_callback=_progress)
        state["status"] = "ready"
    except Exception as e:
        logger.error(f"Geo scan error ({space}): {e}", exc_info=True)
        state.update({"status": "error", "error": str(e)})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_photo_bases(session) -> dict:
    bases = {}
    spaces = available_spaces(session)
    if "shared" in spaces and PHOTO_PATH_SHARED:
        bases["shared"] = PHOTO_PATH_SHARED
    if "personal" in spaces:
        bases["personal"] = session.personal_path
    return bases


def _run_scan_background_space(space: str, photo_base: Path):
    state = _stats_scan_state[space]
    state.update({"status": "scanning", "progress": 0, "total": 0, "album": "", "error": ""})

    def _progress(album_name: str, album_idx: int, total_albums: int, photo_name: str):
        state.update({"progress": album_idx, "total": total_albums, "album": album_name})

    try:
        run_full_scan(photo_base, progress_callback=_progress)
        state["status"] = "ready"
        _invalidate_validity_memo()
    except Exception as e:
        logger.error(f"Stats scan error ({space}): {e}", exc_info=True)
        state.update({"status": "error", "error": str(e)})


# Der Bestandsabgleich kostet einen scandir je Album. Waehrend eines Scans
# pollt die Seite alle 1,5 s /api/stats/status — ohne Bremse liefe er dabei
# staendig. 30 s Gedaechtnis reichen: laenger wartet niemand auf frische
# Zahlen, und ein laufender Scan meldet seinen Fortschritt ohnehin separat.
_VALIDITY_TTL_S = 30
_validity_memo: dict = {}   # str(photo_base) -> (monotonic, bool)


def _cached_validity(photo_base: Path) -> bool:
    key = str(photo_base)
    now = time.monotonic()
    hit = _validity_memo.get(key)
    if hit and (now - hit[0]) < _VALIDITY_TTL_S:
        return hit[1]
    ok = _global_cache_valid(photo_base, _album_dirs(photo_base))
    _validity_memo[key] = (now, ok)
    if not ok:
        logger.info("Stats-Cache veraltet (%s) — Neuberechnung noetig", photo_base.name)
    return ok


def _invalidate_validity_memo():
    _validity_memo.clear()


def _album_dirs(photo_base: Path) -> list:
    """Alle Albumordner eines Space — dieselbe Auswahl wie in run_full_scan,
    damit Gueltigkeitspruefung und Scan denselben Bestand betrachten."""
    try:
        return sorted(
            d for d in photo_base.iterdir()
            if d.is_dir() and (d / "album.json").exists()
        )
    except OSError:
        return []


def _load_global_cache(photo_base: Path):
    """Globalen Cache laden — aber nur, wenn er noch aktuell ist.

    Frueher wurde hier nur geprueft, ob die Datei existiert. Damit waren die
    Statistiken nach dem ersten Scan eingefroren: neue Alben und Fotos
    aenderten die Zahlen nie. `_global_cache_valid` gab es bereits im Scanner,
    wurde aber nirgends aufgerufen. Jetzt vergleicht es die mtime des globalen
    Caches gegen jede album.json und jede .mpd_stats.json — ist etwas neuer,
    liefert diese Funktion None, und der Aufrufer stoesst einen Rescan an.
    Weil die Stufe-1-Caches unveraenderter Alben stehen bleiben, kostet das
    nur so viel wie die tatsaechliche Aenderung."""
    p = photo_base / ".mpd_cache" / "mpd_stats_global.json"
    if not p.exists():
        return None
    if not _cached_validity(photo_base):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _merge_stats(spaces_data: dict) -> dict:
    """Merges cache data from multiple spaces.
    Single space: passthrough (cache format matches frontend expectations).
    Multiple spaces: merge numeric fields additively.
    """
    spaces = list(spaces_data.keys())

    # Single space: return cache data directly
    if len(spaces) == 1:
        data = spaces_data[spaces[0]]
        data["spaces"] = spaces
        return data

    # Multiple spaces: merge
    merged = {
        "version":               "2.0",
        "total_photos":          0,
        "photos_per_year":       {},
        "photos_per_year_month": {},
        "photos_per_year_week":  {},
        "photos_per_month":      {},
        "season_counts":         {},
        "weekday_counts":        {},
        "hour_counts":           {},
        "devices":               {},
        "device_timeline":       [],
        "gps_coverage_pct":      {},
        "avg_filesize_mb_per_year": {},
        "albums_summary":        [],
        "total_size_mb":         0,
        "total_size_mb_per_year": {},
        "spaces":                spaces,
    }

    device_years = {}

    def _add(dst, src):
        for k, v in src.items():
            sk = str(k)
            dst[sk] = dst.get(sk, 0) + v

    for space, data in spaces_data.items():
        if not data:
            continue

        merged["total_photos"] += data.get("total_photos", 0)
        merged["total_size_mb"] += data.get("total_size_mb", 0)

        _add(merged["photos_per_year"], data.get("photos_per_year", {}))
        _add(merged["photos_per_month"], data.get("photos_per_month", {}))
        _add(merged["season_counts"], data.get("season_counts", {}))
        _add(merged["weekday_counts"], data.get("weekday_counts", {}))
        _add(merged["devices"], data.get("devices", {}))

        # hour_counts: cache stores as dict {0: n, 1: n, ...}
        for k, v in data.get("hour_counts", {}).items():
            sk = str(k)
            merged["hour_counts"][sk] = merged["hour_counts"].get(sk, 0) + v

        for year, months in data.get("photos_per_year_month", {}).items():
            if year not in merged["photos_per_year_month"]:
                merged["photos_per_year_month"][year] = {}
            _add(merged["photos_per_year_month"][year], months)

        for year, weeks in data.get("photos_per_year_week", {}).items():
            if year not in merged["photos_per_year_week"]:
                merged["photos_per_year_week"][year] = {}
            _add(merged["photos_per_year_week"][year], weeks)

        for year, pct in data.get("gps_coverage_pct", {}).items():
            if year not in merged["gps_coverage_pct"]:
                merged["gps_coverage_pct"][year] = pct
            else:
                merged["gps_coverage_pct"][year] = round(
                    (merged["gps_coverage_pct"][year] + pct) / 2, 1)

        for year, avg in data.get("avg_filesize_mb_per_year", {}).items():
            if year not in merged["avg_filesize_mb_per_year"]:
                merged["avg_filesize_mb_per_year"][year] = avg
            else:
                merged["avg_filesize_mb_per_year"][year] = round(
                    (merged["avg_filesize_mb_per_year"][year] + avg) / 2, 1)

        for year, size in data.get("total_size_mb_per_year", {}).items():
            merged["total_size_mb_per_year"][year] = \
                merged["total_size_mb_per_year"].get(year, 0) + size

        # device_timeline: cache stores as list [{device, count, first, last}, ...]
        for entry in data.get("device_timeline", []):
            dev = entry.get("device", "")
            if not dev:
                continue
            if dev not in device_years:
                device_years[dev] = {
                    "first": entry.get("first", 9999),
                    "last":  entry.get("last", 0),
                }
            else:
                device_years[dev]["first"] = min(
                    device_years[dev]["first"], entry.get("first", 9999))
                device_years[dev]["last"] = max(
                    device_years[dev]["last"], entry.get("last", 0))

        for album in data.get("albums_summary", []):
            album_copy = album.copy()
            album_copy["space"] = space
            merged["albums_summary"].append(album_copy)

    # Build device_timeline as list (matches scanner output format)
    merged["device_timeline"] = [
        {
            "device": dev,
            "count":  count,
            "first":  device_years.get(dev, {}).get("first", 0),
            "last":   device_years.get(dev, {}).get("last", 0),
        }
        for dev, count in sorted(merged["devices"].items(), key=lambda x: -x[1])
    ]

    merged["albums_summary"].sort(key=lambda x: x.get("photo_count", 0), reverse=True)
    merged["albums_summary"] = merged["albums_summary"][:20]

    ppy = merged["photos_per_year"]
    merged["year_range"] = [min(ppy, default=0), max(ppy, default=0)] if ppy else [0, 0]

    return merged


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/api/stats")
async def get_stats(
    request: Request,
    background_tasks: BackgroundTasks,
    space: str = Query("both", pattern="^(shared|personal|both)$"),
):
    session = require_session(request)
    require_module(session, "stats", request)
    bases   = _get_photo_bases(session)

    if space != "both":
        bases = {s: p for s, p in bases.items() if s == space}

    spaces_data = {}
    needs_scan  = []

    for s, photo_base in bases.items():
        cached = _load_global_cache(photo_base)
        if cached:
            spaces_data[s] = cached
        else:
            needs_scan.append((s, photo_base))

    if needs_scan:
        for s, photo_base in needs_scan:
            if _stats_scan_state[s]["status"] != "scanning":
                background_tasks.add_task(_run_scan_background_space, s, photo_base)

        if not spaces_data:
            return JSONResponse(
                {"detail": "Stats werden berechnet...", "scanning": [s for s, _ in needs_scan]},
                status_code=202,
            )

    return _merge_stats(spaces_data)


@router.get("/api/stats/status")
async def get_stats_status(
    request: Request,
    space: str = Query("both", pattern="^(shared|personal|both)$"),
):
    session = require_session(request)
    require_module(session, "stats", request)
    bases   = _get_photo_bases(session)

    if space != "both":
        bases = {s: p for s, p in bases.items() if s == space}

    result = {}
    for s in bases:
        state = _stats_scan_state.get(s, {})
        cached = _load_global_cache(bases[s])
        result[s] = {
            "scan_status": state.get("status", "idle"),
            "progress":    state.get("progress", 0),
            "total":       state.get("total", 0),
            "album":       state.get("album", ""),
            "cache_valid": cached is not None,
        }

    return result


@router.post("/api/stats/invalidate")
async def invalidate_stats(
    request: Request,
    background_tasks: BackgroundTasks,
    body: InvalidateStatsRequest,
):
    session = require_session(request)
    require_module(session, "stats", request)
    bases   = _get_photo_bases(session)
    space   = body.space
    album   = body.album

    if space != "all":
        bases = {s: p for s, p in bases.items() if s == space}

    _invalidate_validity_memo()

    for s, photo_base in bases.items():
        if album:
            # invalidate_album_cache erwartet den Albumordner, nicht zwei
            # Argumente — der fruehere Aufruf lief in einen TypeError und
            # damit in HTTP 500. Der Name kommt aus dem Request, deshalb
            # gegen Pfad-Traversal absichern.
            if "/" in album or "\\" in album or album.startswith("."):
                raise HTTPException(400, "Ungueltiger Albumname")
            album_dir = photo_base / album
            if album_dir.is_dir():
                invalidate_album_cache(album_dir)
        invalidate_global_cache(photo_base)
        background_tasks.add_task(_run_scan_background_space, s, photo_base)

    return {"ok": True, "invalidated": list(bases.keys())}


@router.get("/stats")
async def stats_page(request: Request):
    path = _FRONTEND / "stats.html"
    if not path.exists():
        raise HTTPException(404, _t("stats_be.frontend_not_found", request))
    return FileResponse(path)


@router.get("/api/stats/text")
async def get_text_stats(
    request: Request,
    space: str = Query("both", pattern="^(shared|personal|both)$"),
):
    session = require_session(request)
    require_module(session, "stats", request)
    bases   = _get_photo_bases(session)

    if space != "both":
        bases = {s: p for s, p in bases.items() if s == space}

    from stats_text import compute_text_stats
    all_stats = {}
    for s, photo_base in bases.items():
        all_stats[s] = compute_text_stats(photo_base)

    return all_stats


@router.get("/api/stats/geo")
async def get_stats_geo(
    request: Request,
    background_tasks: BackgroundTasks,
    space: str = Query("both", pattern="^(shared|personal|both)$"),
):
    """
    Cache-only endpoint. Returns cached geo data immediately, or 202
    "computing" if cache is missing — geocoding runs in the background.
    Frontend should re-poll on 202 (e.g. every 5s).
    """
    session = require_session(request)
    require_module(session, "stats", request)
    bases   = _get_photo_bases(session)

    if space != "both":
        bases = {s: p for s, p in bases.items() if s == space}

    if not MAPTILER_KEY:
        raise HTTPException(503, _t("stats_be.maptiler_not_configured", request))

    from stats_geo import load_geo_cache

    all_geo  = {}
    pending  = []
    for s, photo_base in bases.items():
        cached = load_geo_cache(photo_base)
        if cached:
            all_geo[s] = cached
        else:
            pending.append((s, photo_base))

    # Trigger background geocoding for missing caches (one task per space,
    # with re-entrancy guard so concurrent requests don't double-trigger)
    for s, photo_base in pending:
        if _geo_scan_state[s]["status"] != "scanning":
            background_tasks.add_task(_run_geocoding_background_space, s, photo_base)

    if pending and not all_geo:
        return JSONResponse(
            {"detail": "Geo wird berechnet...",
             "computing": [s for s, _ in pending],
             "status": {s: _geo_scan_state[s] for s, _ in pending}},
            status_code=202,
        )

    return all_geo


@router.get("/api/stats/geo/status")
async def get_stats_geo_status(
    request: Request,
    space: str = Query("both", pattern="^(shared|personal|both)$"),
):
    """Lightweight status check — used by the frontend to poll while
    geocoding runs in the background."""
    session = require_session(request)
    require_module(session, "stats", request)
    bases   = _get_photo_bases(session)

    if space != "both":
        bases = {s: p for s, p in bases.items() if s == space}

    from stats_geo import load_geo_cache
    result = {}
    for s, photo_base in bases.items():
        state  = _geo_scan_state.get(s, {})
        cached = load_geo_cache(photo_base)
        result[s] = {
            "scan_status": state.get("status", "idle"),
            "progress":    state.get("progress", 0),
            "total":       state.get("total", 0),
            "cache_valid": cached is not None,
            "error":       state.get("error", ""),
        }
    return result
