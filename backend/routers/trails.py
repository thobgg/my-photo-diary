"""
routers/trails.py
My Photo Diary v2 – MPD Trails (Standorthistorie, Modul `trails`).

Phase 1 (09/2026, Briefing docs/specs/`TRAILS.md`):
  POST /api/trails/ingest            OwnTracks-HTTP-Endpunkt (Basic/Token-Auth)
  GET  /api/trails/status            Zähler, Quellen, Geräte des Nutzers
  GET  /api/trails/points            Punkte im Zeitraum (optional bbox/thin)
  GET  /api/trails/days              Punkte je Kalendertag (Kalender-Futter)
  POST /api/trails/devices           Gerät anlegen → Ingest-Token (einmalig)
  GET  /api/trails/devices
  DELETE /api/trails/devices/{id}
  POST /api/trails/export            Monatsexport sofort schreiben

Legacy (bleibt für die Web-Seite /trails, wird vom Store abgelöst):
  GET  /api/trails                   GPX-Liste aus PHOTO_SHARED/gpx
  GET  /api/trails/{name}            GPX-Download

Reihenfolge zählt: die neuen festen Pfade stehen VOR `/api/trails/{filename}`.

Fehlertexte bewusst ohne i18n: Konsumenten sind OwnTracks und die
native App, die auf Statuscodes reagieren.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import (FileResponse, JSONResponse, StreamingResponse)
from starlette.background import BackgroundTask

from config import PHOTO_PATH_SHARED
from core import ratelimit, trails_store, userdb
from core.gpx_meta import build_gpx_entry
from core.i18n import t as _t
from core.session import Session
from routers.deps import require_session, require_module, account_modules

logger = logging.getLogger(__name__)
router = APIRouter()

TRAILS_PATH = PHOTO_PATH_SHARED / "gpx"

_DEVICE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_BATCH = 5000

# Passwort-Verifikation (Argon2) ist teuer; OwnTracks schickt im Move-Modus
# sekündlich. Erfolgreiche Prüfungen werden 10 min gemerkt (nur der Hash
# des Geheimnisses, nie das Geheimnis selbst).
_PW_CACHE_TTL = 600
_pw_cache: dict = {}


# ---------------------------------------------------------------------------
# Auth für den Ingest
# ---------------------------------------------------------------------------

def _session_for(rec: userdb.UserRecord) -> Session:
    return Session(user=rec.username, role=rec.role,
                   personal_path=Path(rec.personal_path), is_demo=rec.is_demo)


def _basic_credentials(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("basic "):
        return None, None
    try:
        raw = base64.b64decode(auth[6:].strip()).decode("utf-8")
    except Exception:
        return None, None
    user, _, secret = raw.partition(":")
    return user, secret


def _check_secret(rec: userdb.UserRecord, secret: str) -> Optional[str]:
    """Gerätetoken → device_id; MPD-Passwort → '' (Gerät kommt aus dem
    Kontext); sonst None."""
    dev = trails_store.verify_device_token(rec.username, secret)
    if dev:
        return dev
    key = (rec.username, hashlib.sha256(secret.encode()).hexdigest())
    now = time.time()
    exp = _pw_cache.get(key)
    if exp and exp > now:
        return ""
    if userdb.authenticate(rec.username, secret) is not None:
        _pw_cache[key] = now + _PW_CACHE_TTL
        if len(_pw_cache) > 256:
            for k in [k for k, v in _pw_cache.items() if v <= now]:
                _pw_cache.pop(k, None)
        return ""
    return None


def _ingest_auth(request: Request):
    """→ (username, device_id). Auth-Wege, in dieser Reihenfolge:
    1. HTTP Basic (OwnTracks: Benutzername + Passwort im HTTP-Modus) —
       das Passwort ist entweder ein Gerätetoken oder das MPD-Passwort.
    2. Query ?user=…&token=… für Clients ohne Basic-Auth.
    Gerät: ?device= > X-Limit-D-Header (OwnTracks) > Token-Gerät > 'default'."""
    ip = request.client.host if request.client else "unknown"
    if ratelimit.check(ip) > 0:
        raise HTTPException(429, "Zu viele Fehlversuche — kurz warten")

    user, secret = _basic_credentials(request)
    if not user:
        user = request.query_params.get("user") or request.headers.get("X-Limit-U")
        secret = request.query_params.get("token", "")
    if not user or not secret:
        ratelimit.record_failure(ip)
        raise HTTPException(401, "Zugangsdaten fehlen",
                            headers={"WWW-Authenticate": 'Basic realm="MPD Trails"'})

    rec = userdb.lookup(user)
    if rec is None or rec.is_demo:
        ratelimit.record_failure(ip)
        raise HTTPException(401, "Zugangsdaten falsch")
    token_dev = _check_secret(rec, secret)
    if token_dev is None:
        ratelimit.record_failure(ip)
        raise HTTPException(401, "Zugangsdaten falsch")
    # account_modules statt user_modules: seit dem 03.11.2026 dasselbe
    # Ergebnis; die Trennung stammt aus der Lizenzzeit (siehe deps.py).
    if "trails" not in account_modules(_session_for(rec)):
        raise HTTPException(403, "Modul trails nicht freigeschaltet")

    device = (request.query_params.get("device")
              or request.headers.get("X-Limit-D")
              or token_dev or "default")
    if not _DEVICE_RE.match(device):
        raise HTTPException(400, "device ungueltig")
    return rec.username, device


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

@router.get("/api/trails/ingest")
async def ingest_get():
    """Browser-Aufruf der Ingest-Adresse: sonst fiele der GET in die
    Legacy-Route /api/trails/{filename} („GPX 'ingest' nicht gefunden")."""
    raise HTTPException(405, "Nur POST — das ist die Empfangsadresse fuer "
                             "OwnTracks (HTTP-Modus). Status: GET /api/trails/status")


@router.post("/api/trails/ingest")
async def ingest(request: Request):
    """OwnTracks-HTTP-Modus: die App POSTet je Nachricht ein JSON-Objekt
    und erwartet als Antwort ein JSON-Array (Befehle/Karten; hier leer).
    Listen werden ebenfalls angenommen (Nachspielen von Archiven).
    Der Pfad steht in main._PUBLIC_PATHS — diese Funktion ist das einzige
    Auth-Gate."""
    user, device = _ingest_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "JSON erwartet")
    msgs = body if isinstance(body, list) else [body]
    if len(msgs) > _MAX_BATCH:
        raise HTTPException(413, f"max. {_MAX_BATCH} Nachrichten je Aufruf")
    counts = {"point": 0, "event": 0, "dup": 0, "ignored": 0}
    for m in msgs:
        # OwnTracks nennt das Gerät auch in der Nachricht (tid = 2 Zeichen,
        # nicht eindeutig) — die Zuordnung bleibt beim Auth-Kontext.
        counts[trails_store.ingest_owntracks(user, device, m)] += 1
    if counts["point"] or counts["event"]:
        logger.debug("Trails ingest %s/%s: %s", user, device, counts)
    # OwnTracks verlangt ein Array; die Zähler gehen für Skripte in Header.
    return JSONResponse([], headers={"X-Trails-Result": ",".join(
        f"{k}={v}" for k, v in counts.items())})


# ---------------------------------------------------------------------------
# Abfragen (Session-Auth, Modul-Gate)
# ---------------------------------------------------------------------------

def _guard(request: Request) -> Session:
    session = require_session(request)
    require_module(session, "trails", request)
    if session.is_demo:
        raise HTTPException(403, _t("trails.demo_unavailable", request))
    return session


def _parse_ts(v: Optional[str]) -> Optional[int]:
    """Unix-Sekunden oder ISO-8601 (mit/ohne Offset; ohne = UTC)."""
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "Zeitangabe ungueltig (Unix-Sekunden oder ISO-8601)")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _day_range(date: str, tz: int):
    try:
        d = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(400, "date als YYYY-MM-DD")
    start = d - timedelta(minutes=tz)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


@router.get("/api/trails/status")
async def trails_status(request: Request):
    session = _guard(request)
    return trails_store.status(session.user)


@router.get("/api/trails/points")
async def trails_points(
    request: Request,
    date: Optional[str] = Query(None, description="Kalendertag YYYY-MM-DD (mit tz)"),
    tz: int = Query(0, ge=-900, le=900, description="Minuten-Offset der Lokalzeit (+120 = MESZ)"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = None,
    bbox: Optional[str] = Query(None, description="min_lat,min_lon,max_lat,max_lon"),
    source: Optional[str] = None,
    thin: Optional[int] = Query(None, ge=2, le=50000),
    limit: int = Query(20000, ge=1, le=100000),
    raw: bool = False,
):
    session = _guard(request)
    if date:
        a, b = _day_range(date, tz)
    else:
        a, b = _parse_ts(from_), _parse_ts(to)
        if a is None or b is None:
            raise HTTPException(400, "date oder from+to angeben")
    if b <= a:
        raise HTTPException(400, "to muss nach from liegen")
    if b - a > 400 * 86400:
        raise HTTPException(400, "Zeitraum max. 400 Tage")
    box = None
    if bbox:
        try:
            parts = [float(x) for x in bbox.split(",")]
            if len(parts) != 4:
                raise ValueError
            box = (parts[0], parts[1], parts[2], parts[3])
        except ValueError:
            raise HTTPException(400, "bbox als min_lat,min_lon,max_lat,max_lon")
    res = trails_store.query_points(session.user, a, b, bbox=box, source=source,
                                    limit=limit, thin=thin, with_raw=raw)
    res.update({"from": a, "to": b})
    return res


@router.get("/api/trails/days")
async def trails_days(
    request: Request,
    year: Optional[int] = Query(None, ge=1970, le=2200),
    month: Optional[int] = Query(None, ge=1, le=12),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = None,
    tz: int = Query(0, ge=-900, le=900),
):
    """Punkte je Kalendertag. Entweder year(+month) oder from+to."""
    session = _guard(request)
    if year:
        start = datetime(year, month or 1, 1, tzinfo=timezone.utc)
        if month:
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        a = int((start - timedelta(minutes=tz)).timestamp())
        b = int((end - timedelta(minutes=tz)).timestamp())
    else:
        a, b = _parse_ts(from_), _parse_ts(to)
        if a is None or b is None:
            raise HTTPException(400, "year(+month) oder from+to angeben")
    if b - a > 400 * 86400:
        raise HTTPException(400, "Zeitraum max. 400 Tage")
    return {"days": trails_store.day_counts(session.user, a, b, tz), "from": a, "to": b}


# ---------------------------------------------------------------------------
# Phase 3: Tag, Besuche, Aktivitäten, Orte, Heatmap, Export
# ---------------------------------------------------------------------------

def _range(request_date: Optional[str], tz: int, from_: Optional[str], to: Optional[str],
           max_days: int = 400):
    if request_date:
        a, b = _day_range(request_date, tz)
    else:
        a, b = _parse_ts(from_), _parse_ts(to)
        if a is None or b is None:
            raise HTTPException(400, "date oder from+to angeben")
    if b <= a:
        raise HTTPException(400, "to muss nach from liegen")
    if b - a > max_days * 86400:
        raise HTTPException(400, f"Zeitraum max. {max_days} Tage")
    return a, b


def _bbox(bbox: Optional[str]):
    if not bbox:
        return None
    try:
        parts = [float(x) for x in bbox.split(",")]
        if len(parts) != 4:
            raise ValueError
        return (parts[0], parts[1], parts[2], parts[3])
    except ValueError:
        raise HTTPException(400, "bbox als min_lat,min_lon,max_lat,max_lon")


@router.get("/api/trails/day")
async def trails_day(
    request: Request,
    date: str = Query(..., description="YYYY-MM-DD"),
    tz: int = Query(0, ge=-900, le=900),
    thin: int = Query(2000, ge=2, le=50000),
):
    """„Wo war ich?" in einem Aufruf: Punkte des Tages (ausgedünnt), Besuche,
    Aktivitäten, Zähler. Für Lightbox, Zeitstrahl und Trails-Screen."""
    session = _guard(request)
    a, b = _day_range(date, tz)
    pts = trails_store.query_points(session.user, a, b, thin=thin)
    visits = trails_store.query_visits(session.user, a, b)
    acts = trails_store.query_activities(session.user, a, b)
    return {"date": date, "tz": tz, "from": a, "to": b,
            "points": pts["points"], "points_total": pts["total"], "thinned": pts["thinned"],
            "visits": visits, "activities": acts}


@router.get("/api/trails/visits")
async def trails_visits(
    request: Request,
    date: Optional[str] = None, tz: int = Query(0, ge=-900, le=900),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
    raw: bool = False, limit: int = Query(5000, ge=1, le=50000),
):
    session = _guard(request)
    a, b = _range(date, tz, from_, to)
    return {"from": a, "to": b,
            "visits": trails_store.query_visits(session.user, a, b, with_raw=raw, limit=limit)}


@router.get("/api/trails/activities")
async def trails_activities(
    request: Request,
    date: Optional[str] = None, tz: int = Query(0, ge=-900, le=900),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
    raw: bool = False, limit: int = Query(5000, ge=1, le=50000),
):
    session = _guard(request)
    a, b = _range(date, tz, from_, to)
    return {"from": a, "to": b,
            "activities": trails_store.query_activities(session.user, a, b, with_raw=raw, limit=limit)}


class PlaceNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source:    str = Field(min_length=1, max_length=40)
    place_ref: str = Field(min_length=1, max_length=200)
    name:      Optional[str] = Field(None, max_length=80)   # leer/None = zuruecknehmen
    user:      Optional[str] = None


@router.put("/api/trails/places/name")
async def trails_place_name(request: Request, body: PlaceNameRequest):
    """Eigenen Ortsnamen setzen (08.09.2026): „Zuhause" statt „Hauptstrasse
    12". Gilt fuer alle Besuche an diesem Ort, auch kuenftige; der Nachtlauf
    ueberschreibt ihn nie. Leerer Name nimmt ihn zurueck, der OSM-Name
    erscheint wieder."""
    session = _guard(request)
    target = _target_user(session, body.user)
    try:
        res = await asyncio.to_thread(trails_store.set_place_name, target,
                                      body.source, body.place_ref, body.name)
    except KeyError:
        raise HTTPException(404, "Kein Trails-Speicher")
    except LookupError:
        raise HTTPException(404, "Ort unbekannt — kein Besuch mit dieser Kennung")
    return {"user": target, **res}


@router.get("/api/trails/places")
async def trails_places(
    request: Request,
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
    limit: int = Query(50, ge=1, le=1000),
):
    """Orte nach Besuchshäufigkeit („wie oft war ich hier"), optional im Zeitraum."""
    session = _guard(request)
    a, b = _parse_ts(from_), _parse_ts(to)
    if (a is None) != (b is None):
        raise HTTPException(400, "from und to zusammen angeben")
    return {"places": trails_store.top_places(session.user, limit=limit, ts_from=a, ts_to=b)}


@router.get("/api/trails/heatmap")
async def trails_heatmap(
    request: Request,
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
    year: Optional[int] = Query(None, ge=1970, le=2200),
    cell: float = Query(0.01, ge=0.0005, le=1.0, description="Zellgröße in Grad (0.01 ≈ 1 km)"),
    bbox: Optional[str] = None,
    limit: int = Query(20000, ge=1, le=200000),
):
    """Rasterzählung über beliebige Zeiträume (bis 50 Jahre): [lat, lon, n] je Zelle."""
    session = _guard(request)
    if year:
        a = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp())
        b = int(datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp())
    else:
        a, b = _range(None, 0, from_, to, max_days=50 * 366)
    res = trails_store.heatmap(session.user, a, b, cell=cell, bbox=_bbox(bbox), limit=limit)
    res.update({"from": a, "to": b})
    return res


def _thin_step(user: str, a: int, b: int, thin: Optional[int]) -> int:
    """Jeden k-ten Punkt ausgeben, damit `thin` (Zielanzahl) auch im Strom
    funktioniert — ohne alles vorher in den Speicher zu holen."""
    if not thin:
        return 1
    total = trails_store.count_points(user, a, b)
    return max(1, total // thin) if total > thin else 1


def _gpx_stream(points, name: str):
    from xml.sax.saxutils import escape
    yield ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<gpx version="1.1" creator="My Photo Diary Trails" '
           'xmlns="http://www.topografix.com/GPX/1/1">\n'
           f"<trk><name>{escape(name)}</name><trkseg>\n")
    for p in points:
        if p["lat"] is None or p["lon"] is None:
            continue
        t = datetime.fromtimestamp(p["tst"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ele = f"<ele>{p['alt']}</ele>" if p.get("alt") is not None else ""
        yield f'<trkpt lat="{p["lat"]}" lon="{p["lon"]}">{ele}<time>{t}</time></trkpt>\n'
    yield "</trkseg></trk></gpx>\n"


def _geojson_stream(points, visits, a: int, b: int):
    """FeatureCollection im Strom: erst die Spur, dann die Besuche. Die
    Punktzahl steht in den properties *nach* der Geometrie — beim Schreiben
    ist sie vorher noch nicht bekannt, die Reihenfolge der Schlüssel ist in
    JSON frei."""
    yield ('{"type":"FeatureCollection","features":[\n'
           '{"type":"Feature","geometry":{"type":"LineString","coordinates":[')
    n = 0
    for p in points:
        if p["lat"] is None or p["lon"] is None:
            continue
        yield ("," if n else "") + f'[{p["lon"]},{p["lat"]}]'
        n += 1
    yield (']},"properties":{"kind":"track","points":%d,"from":%d,"to":%d}}' % (n, a, b))
    for v in visits:
        if v["lat"] is None or v["lon"] is None:
            continue
        yield ",\n" + json.dumps(
            {"type": "Feature",
             "geometry": {"type": "Point", "coordinates": [v["lon"], v["lat"]]},
             "properties": {"kind": "visit", "name": v["place_name"],
                            "start": v["start_ts"], "end": v["end_ts"],
                            "source": v["source"]}}, ensure_ascii=False)
    yield "\n]}\n"


@router.get("/api/trails/export")
async def trails_export_file(
    request: Request,
    format: str = Query("geojson", pattern="^(geojson|gpx)$"),
    date: Optional[str] = None, tz: int = Query(0, ge=-900, le=900),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
    thin: Optional[int] = Query(None, ge=2, le=100000),
    user: Optional[str] = None,
):
    """Punkte eines Zeitraums als Datei — GeoJSON (LineString + Besuche als
    Points) oder GPX (Track). Wird im Strom geschrieben, **ohne Obergrenze**:
    ein Export, der still abschneidet, wäre kein Export. Für das
    vollständige Roharchiv siehe `/api/trails/archive`."""
    session = _guard(request)
    target = _target_user(session, user)
    a, b = _range(date, tz, from_, to, max_days=8000)
    step = _thin_step(target, a, b, thin)
    label = date or f"{a}-{b}"

    def _pts():
        for i, p in enumerate(trails_store.iter_points(target, a, b)):
            if i % step == 0:
                yield p

    if format == "gpx":
        return StreamingResponse(
            _gpx_stream(_pts(), f"MPD Trails {label}"), media_type="application/gpx+xml",
            headers={"Content-Disposition": f'attachment; filename="trails-{label}.gpx"'})
    visits = trails_store.query_visits(target, a, b)
    return StreamingResponse(
        _geojson_stream(_pts(), visits, a, b), media_type="application/geo+json",
        headers={"Content-Disposition": f'attachment; filename="trails-{label}.geojson"'})


@router.post("/api/trails/derive")
async def trails_derive(
    request: Request,
    date: Optional[str] = None, tz: int = Query(0, ge=-900, le=900),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
):
    """Besuche und Wege aus den eigenen Rohpunkten (OwnTracks u. a.) für den
    Zeitraum neu ableiten — sonst macht das der Nachtjob. Ergebnisse als
    source 'mpd', bestehende 'mpd'-Ableitungen im Fenster werden ersetzt."""
    session = _guard(request)
    from core import trails_derive
    if date or from_ or to:
        a, b = _range(date, tz, from_, to, max_days=62)
        res = await asyncio.to_thread(trails_derive.derive_range, session.user, a, b)
    else:
        res = await asyncio.to_thread(trails_derive.derive_pending, session.user)
        a = b = None
        if res is None:
            return {"derived": False, "reason": "nichts Neues seit dem letzten Lauf"}
    return {"derived": True, "from": a, "to": b, **res}


# ---------------------------------------------------------------------------
# Archiv herunterladen (Mitnahme, kein Lock-in)
# ---------------------------------------------------------------------------

_ARCHIVE_RE = re.compile(
    r"^(?:\d{4}-\d{2}(?:\.derived)?|places)\.jsonl(?:\.gz)?$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


@router.get("/api/trails/archive")
async def trails_archive_list(request: Request, user: Optional[str] = None):
    """Das nächtlich geschriebene Roharchiv: je Monat eine Datei mit einer
    Zeile pro Punkt/Ereignis (unveränderte Rohnachricht), dazu die
    abgeleiteten Besuche und Wege und das Ortsverzeichnis. Wer das hier
    herunterlädt, hat alles."""
    session = _guard(request)
    target = _target_user(session, user)
    files = trails_store.list_export_files(target)
    return {"user": target, "files": files,
            "bytes": sum(f["bytes"] for f in files),
            "hint": "Einzeln über /api/trails/archive/<name>, alles als "
                    "/api/trails/archive.zip"}


@router.get("/api/trails/archive.zip")
async def trails_archive_zip(request: Request, user: Optional[str] = None,
                             from_: Optional[str] = Query(None, alias="from"),
                             to: Optional[str] = None):
    """Alle Archivdateien als ZIP; `from`/`to` als YYYY-MM grenzen ein.
    Das Ortsverzeichnis liegt immer bei."""
    session = _guard(request)
    target = _target_user(session, user)
    for v in (from_, to):
        if v and not _MONTH_RE.match(v):
            raise HTTPException(400, "from/to als YYYY-MM")
    files = [f for f in trails_store.list_export_files(target)
             if f["month"] is None
             or ((not from_ or f["month"] >= from_) and (not to or f["month"] <= to))]
    if not files:
        raise HTTPException(404, "Archiv ist leer — erst POST /api/trails/export")

    d = trails_store.export_dir(target)
    fd, tmp = tempfile.mkstemp(prefix="trails-archive-", suffix=".zip")
    os.close(fd)

    def _build():
        # Schon gepackte Dateien nur ablegen, nicht erneut komprimieren —
        # das kostet Rechenzeit und bringt nichts (14.09.2026).
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in files:
                art = (zipfile.ZIP_STORED if f["name"].endswith(".gz")
                       else zipfile.ZIP_DEFLATED)
                z.write(d / f["name"], arcname=f"trails-{target}/{f['name']}",
                        compress_type=art)
    await asyncio.to_thread(_build)
    label = f"{from_ or 'anfang'}_{to or 'heute'}"
    logger.info("Trails Archiv-ZIP %s: %d Dateien", target, len(files))
    return FileResponse(
        tmp, media_type="application/zip", filename=f"trails-{target}-{label}.zip",
        background=BackgroundTask(lambda: os.unlink(tmp)))


@router.get("/api/trails/archive/{name}")
async def trails_archive_file(request: Request, name: str, user: Optional[str] = None):
    """Eine Archivdatei im Original (JSON Lines)."""
    session = _guard(request)
    target = _target_user(session, user)
    if not _ARCHIVE_RE.match(name):
        raise HTTPException(400, "Dateiname ungueltig")
    path = trails_store.export_dir(target) / name
    if not path.is_file():
        raise HTTPException(404, "Datei nicht im Archiv")
    # Gepackt seit 14.09.2026. Bewusst NICHT hier auspacken: Der Sinn der
    # Datei ist, unveraendert beim Nutzer zu landen.
    typ = "application/gzip" if name.endswith(".gz") else "application/x-ndjson"
    return FileResponse(path, media_type=typ, filename=name)


# ---------------------------------------------------------------------------
# Ortsnamen nachtragen
# ---------------------------------------------------------------------------

@router.get("/api/trails/places/pending")
async def trails_places_pending(request: Request, user: Optional[str] = None):
    """Was an Ortsnamen fehlt — ohne Netz, in Sekunden beantwortet.
    Zeigt auch, wie viele Nächte der Nachtrag beim eingestellten Takt
    dauert."""
    session = _guard(request)
    target = _target_user(session, user)
    from core import trails_places
    return {"user": target, **trails_places.plan(target)}


@router.post("/api/trails/places/backfill")
async def trails_places_backfill(request: Request, limit: int = Query(20, ge=1, le=2000),
                                 user: Optional[str] = None):
    """Ortsnamen sofort nachtragen, die wichtigsten zuerst — sonst macht
    das der Nachtjob.

    **Dauert `limit` × Takt.** Beim öffentlichen Dienst sind das 15 s je
    Abfrage, 20 Orte also fünf Minuten. Die Vorgabe ist deshalb klein."""
    session = _guard(request)
    target = _target_user(session, user)
    from core import trails_places
    res = await asyncio.to_thread(trails_places.backfill, target, budget=limit)
    return {"user": target, **res}


# ---------------------------------------------------------------------------
# Google-Zeitachse direkt einlesen
# ---------------------------------------------------------------------------

def _import_datei(name: str) -> Path:
    """Dateiname → Pfad im Einlieferungsordner. Nur dort, und nur JSON:
    die Route darf nicht zum Leseloch für den ganzen Server werden.

    Der Ordner liegt unter `/data` und nicht im Fotobestand — MPD-eigene
    Daten gehören an eine Stelle, nicht zwischen die Bilder."""
    import config as _config
    if not name or len(name) > 255 or "\x00" in name:
        raise HTTPException(400, "Dateiname fehlt")
    _config.IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    basis = _config.IMPORT_DIR.resolve()
    pfad = (basis / name).resolve()
    if basis not in pfad.parents and pfad != basis:
        raise HTTPException(400, "Datei muss im Einlieferungsordner liegen")
    if pfad.suffix.lower() != ".json":
        raise HTTPException(400, "Nur .json")
    if not pfad.is_file():
        raise HTTPException(404, f"Datei nicht gefunden: {name}")
    return pfad


@router.post("/api/trails/import/timeline")
async def trails_import_timeline(request: Request):
    """Google-Zeitachse (Handy-Format) direkt einlesen.

    Body: `{"file": "Zeitachse.json", "dry": true, "replace": true,
            "confirm": "google", "user": …}`

    `dry` (Vorgabe) zählt nur und schreibt nichts — erst vergleichen, dann
    schreiben. `replace` löscht den bisherigen Google-Bestand, bevor der
    neue geschrieben wird; sonst stünde der alte, unvollständige Satz
    daneben. Ein echter Lauf mit `replace` verlangt `confirm: "google"`.

    Die Datei muss im Einlieferungsordner liegen (`/data/import`, auf der
    NAS `/volume1/mpd-data/import`). Ein voller Lauf dauert bei ~150.000
    Punkten eine gute Minute."""
    session = _guard(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except Exception:
        raise HTTPException(400, "JSON-Objekt erwartet")

    target = _target_user(session, body.get("user"))
    pfad = _import_datei(str(body.get("file") or "").strip())
    trocken = bool(body.get("dry", True))
    ersetzen = bool(body.get("replace", True))
    if not trocken and ersetzen and str(body.get("confirm") or "") != "google":
        raise HTTPException(400, 'Echter Lauf mit replace verlangt confirm: "google"')

    from core import trails_timeline
    try:
        res = await asyncio.to_thread(trails_timeline.importieren, target, pfad,
                                      trocken=trocken, ersetzen=ersetzen)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not trocken:
        logger.warning("Zeitachse eingelesen fuer %s aus %s: %s",
                       target, pfad.name, res.get("geschrieben"))
    return {"user": target, **res}


# ---------------------------------------------------------------------------
# Sicherungspunkt (vor jedem Eingriff, der Daten ersetzt)
# ---------------------------------------------------------------------------

_SNAP_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}-\d{8}-\d{6}\.sqlite$")


@router.post("/api/trails/snapshot")
async def trails_snapshot_create(request: Request, user: Optional[str] = None):
    """Konsistente Kopie der Datenbank anlegen, im laufenden Betrieb.

    Gedacht als Netz vor Eingriffen, die Bestehendes ersetzen: ein Import,
    der eine Quelle austauscht, oder das Löschen einer Quelle. Zurück heißt
    dann: Datei an die Stelle der Datenbank kopieren, Container neu starten.
    Der Monatsexport ist eine Ergänzung, kein Ersatz — er trägt die
    Rohnachrichten, aber niemand kann sie heute zurücklesen."""
    session = _guard(request)
    target = _target_user(session, user)
    res = await asyncio.to_thread(trails_store.create_snapshot, target)
    if res is None:
        raise HTTPException(404, "Kein Speicher für diesen Nutzer")
    return {"user": target, **res,
            "hint": "Herunterladen über /api/trails/snapshot/<name>"}


@router.get("/api/trails/snapshots")
async def trails_snapshot_list(request: Request, user: Optional[str] = None):
    session = _guard(request)
    target = _target_user(session, user)
    snaps = trails_store.list_snapshots(target)
    return {"user": target, "snapshots": snaps,
            "bytes": sum(s["bytes"] for s in snaps)}


@router.get("/api/trails/snapshot/{name}")
async def trails_snapshot_download(request: Request, name: str,
                                   user: Optional[str] = None):
    session = _guard(request)
    target = _target_user(session, user)
    if not _SNAP_RE.match(name):
        raise HTTPException(400, "Dateiname ungueltig")
    path = trails_store.snapshot_dir(target) / name
    if not path.is_file():
        raise HTTPException(404, "Sicherungspunkt nicht gefunden")
    return FileResponse(path, media_type="application/vnd.sqlite3", filename=name)


@router.delete("/api/trails/snapshot/{name}")
async def trails_snapshot_delete(request: Request, name: str,
                                 user: Optional[str] = None):
    session = _guard(request)
    target = _target_user(session, user)
    if not _SNAP_RE.match(name):
        raise HTTPException(400, "Dateiname ungueltig")
    if not trails_store.delete_snapshot(target, name):
        raise HTTPException(404, "Sicherungspunkt nicht gefunden")
    return {"ok": True, "deleted": name}


# ---------------------------------------------------------------------------
# Quellen verwalten (Import rückgängig, Umstieg aufräumen)
# ---------------------------------------------------------------------------

def _target_user(session: Session, user: Optional[str]) -> str:
    """Eigener Speicher, oder mit Admin-Rolle der eines anderen Nutzers."""
    if not user or user == session.user:
        return session.user
    if session.role != "admin":
        raise HTTPException(403, "Fremde Speicher darf nur ein Admin verwalten")
    rec = userdb.lookup(user)
    if rec is None:
        raise HTTPException(404, "Nutzer unbekannt")
    return rec.username


@router.get("/api/trails/sources")
async def trails_sources(request: Request, user: Optional[str] = None):
    """Welche Quellen liegen im Speicher, mit wie vielen Zeilen und über
    welchen Zeitraum. Admin darf mit ?user= in fremde Speicher sehen."""
    session = _guard(request)
    target = _target_user(session, user)
    return {"user": target, "sources": trails_store.source_stats(target)}


@router.post("/api/trails/sources/delete")
async def trails_source_delete(request: Request):
    """Body: {"source": "dawarich", "confirm": "dawarich",
              "from": …, "to": …, "user": …}

    Mit Zeitfenster werden nur die **abgeleiteten** Besuche und Wege dieser
    Quelle entfernt, deren Start im Fenster liegt — Rohpunkte bleiben. Das
    ist der Umstiegsfall: die Altquelle hört dort auf, wo die eigene
    Erkennung beginnt.

    Ohne Zeitfenster fällt die Quelle komplett, samt Rohpunkten, und zwar
    als Präfix ('google' trifft auch 'google:h1'). Das ist der Rückweg aus
    einem missglückten Import.

    `confirm` muss die Quelle wiederholen, sonst 400."""
    session = _guard(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except Exception:
        raise HTTPException(400, "JSON-Objekt erwartet")

    source = str(body.get("source") or "").strip()
    if not source or len(source) > 64:
        raise HTTPException(400, "source fehlt")
    if str(body.get("confirm") or "") != source:
        raise HTTPException(400, "confirm muss die Quelle wiederholen")
    target = _target_user(session, body.get("user"))

    def _ts(v):
        return None if v is None else _parse_ts(str(v))
    a, b = _ts(body.get("from")), _ts(body.get("to"))
    if (a is None) != (b is None):
        raise HTTPException(400, "from und to nur gemeinsam")

    if a is not None:
        if b <= a:
            raise HTTPException(400, "to muss nach from liegen")
        deleted = await asyncio.to_thread(trails_store.delete_derived, target, source, a, b)
        scope = "derived"
    else:
        deleted = await asyncio.to_thread(trails_store.delete_source, target, source)
        scope = "all"
    logger.warning("Trails Quelle geloescht (%s) %s/%s [%s,%s): %s",
                   scope, target, source, a, b, deleted)
    return {"user": target, "source": source, "scope": scope,
            "from": a, "to": b, "deleted": deleted}


# ---------------------------------------------------------------------------
# Geräte
# ---------------------------------------------------------------------------

@router.get("/api/trails/devices")
async def trails_devices(request: Request):
    session = _guard(request)
    return {"devices": trails_store.list_devices(session.user)}


@router.post("/api/trails/devices")
async def trails_device_create(request: Request):
    """Body: {"device_id": "s25u", "name": "Handy"} → Token
    (einmalig im Klartext). Nochmaliges Anlegen derselben device_id
    erneuert den Token."""
    session = _guard(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except Exception:
        raise HTTPException(400, "JSON-Objekt erwartet")
    device_id = str(body.get("device_id") or "").strip()
    if not _DEVICE_RE.match(device_id):
        raise HTTPException(400, "device_id: 1-64 Zeichen aus A-Z a-z 0-9 . _ -")
    name = str(body.get("name") or "").strip()[:80] or None
    token = trails_store.create_device(session.user, device_id, name)
    logger.info("Trails device angelegt: %s/%s", session.user, device_id)
    return {"device_id": device_id, "name": name, "token": token,
            "ingest_url": "/api/trails/ingest",
            "hint": "OwnTracks: HTTP-Modus, URL = Basis + ingest_url, "
                    "Benutzer = MPD-Benutzername, Passwort = dieser Token, "
                    "Geräte-ID = device_id"}


@router.delete("/api/trails/devices/{device_id}")
async def trails_device_delete(request: Request, device_id: str):
    session = _guard(request)
    if not trails_store.delete_device(session.user, device_id):
        raise HTTPException(404, "Geraet unbekannt")
    return {"ok": True}


@router.post("/api/trails/export")
async def trails_export(request: Request, all: bool = False, user: Optional[str] = None):
    """Geänderte Monate sofort als Zeilen-JSON schreiben (sonst nächtlich).

    `?all=1` baut das Archiv **vollständig** neu, über alle Monate, in denen
    etwas liegt. Nötig für Altbestand aus einem Import: die Vormerkung kennt
    nur Änderungen, ein 2014 importierter Monat ist nie „geändert" und
    bekäme sonst nie seine Datei mit Besuchen und Wegen. Läuft bei großen
    Beständen einige Minuten."""
    session = _guard(request)
    target = _target_user(session, user)
    months = trails_store.all_months(target) if all else None
    done = await asyncio.to_thread(trails_store.export_months, target, months)
    return {"user": target, "exported": done, "count": len(done)}


# ---------------------------------------------------------------------------
# Legacy: GPX-Ordner (Web-Seite /trails) — unverändert
# ---------------------------------------------------------------------------

@router.get("/api/trails")
async def list_trails(request: Request):
    session = require_session(request)
    require_module(session, "trails", request)
    if session.is_demo:
        raise HTTPException(403, _t("trails.demo_unavailable", request))
    if not TRAILS_PATH.exists():
        return {"trails": [], "path": str(TRAILS_PATH)}

    files = sorted(TRAILS_PATH.glob("*.gpx"), reverse=True)
    trails = [build_gpx_entry(f) for f in files]
    return {"trails": trails, "count": len(trails), "path": str(TRAILS_PATH)}


@router.get("/api/trails/{filename}")
async def get_trail(request: Request, filename: str):
    session = require_session(request)
    require_module(session, "trails", request)
    if session.is_demo:
        raise HTTPException(403, _t("trails.demo_unavailable", request))
    if ".." in filename or "/" in filename:
        raise HTTPException(400, _t("trails.invalid_filename", request))
    path = TRAILS_PATH / filename
    if not path.exists() or path.suffix != ".gpx":
        raise HTTPException(404, _t("trails.gpx_not_found", request, {"filename": filename}))
    return FileResponse(path, media_type="application/gpx+xml",
                        headers={"Cache-Control": "public, max-age=3600"})
