"""
core/tours_index.py — Alle Touren des Familienbestands, egal wo sie liegen

Spec: privat/docs/specs/TOURS.md (28.09.2026). Bis dahin lagen alle GPX flach in
`shared/tours/`, und `/tours` las nur diesen Ordner. Jetzt gilt: offen im
Durchlauf-Ordner des Jahres (`shared/2024/`), eingefuegt im Albumordner.
`/tours` bleibt die Uebersicht ueber ALLE — Ablage und Ansicht sind
getrennt, wie bei der Timeline.

Je Tour liefert der Index:
  * wo sie liegt (`folder`, `kind`: durchlauf / album / ordner / tours)
  * wer sie benutzt (`used_in`) — aus allen album.json, auch ueber
    `source_album`. Das ist die Loeschsperre.
  * Werte aus den TRACKPUNKTEN (km, Dauer, Punktzahl), nicht mehr allein
    aus dem selbst geschriebenen `<desc>` der alten Exporte. Fremde
    Exporte (Huawei, Komoot) haben diesen `<desc>` nicht.
  * `stub`: Grund, wenn die Tour ein Stummel ist — nur markiert, geloescht
    wird nie automatisch.

Parsen ist der teure Teil. Der Cache haengt an (Name, Groesse, mtime_ns)
statt am Pfad: Ein Verschieben (Durchlauf → Album) behaelt mtime, die
Tour wird danach nicht neu gelesen. Er liegt auch auf der Platte, damit
ein Neustart nicht alles neu liest.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.gpx_meta import SPORT_LABELS, parse_gpx_meta

logger = logging.getLogger(__name__)

# Sammelordner bis zum Umzug (TOURS.md §5). Wird weiter gelesen, solange
# er existiert — sonst waeren die Touren zwischen Paket und Umzug weg.
LEGACY_FOLDER = "tours"

# Stummel-Grenzen (TOURS.md §4.1). Geschaetzt; der Probelauf des Umzugs
# zeigt, ob sie passen.
STUB_MIN_KM     = 0.5
STUB_MIN_SEC    = 5 * 60
STUB_MIN_POINTS = 20

_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_DURCHLAUF_RE = re.compile(r"^\d{4}$")   # wie routers.albums.is_durchlauf


def folder_kind(name: str, folder: Path) -> str:
    if name == LEGACY_FOLDER:
        return "tours"
    if _DURCHLAUF_RE.fullmatch(name):
        return "durchlauf"
    if (folder / "album.json").is_file():
        return "album"
    return "ordner"


# ---------------------------------------------------------------------------
# GPX lesen
# ---------------------------------------------------------------------------

def _local(tag: str) -> str:
    """Tag ohne Namespace — Huawei, Komoot, Garmin haengen je eigene an."""
    return tag.rsplit("}", 1)[-1]


def _parse_time(s: str) -> Optional[datetime]:
    s = (s or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _haversine_km(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0088 * math.asin(math.sqrt(min(1.0, h)))


def track_stats(path: Path) -> dict:
    """km, Dauer, Punktzahl aus trkpt/rtept. Eine abgebrochene Datei (nicht
    wohlgeformt) liefert, was bis zum Bruch lesbar war, und `readable=False`.

    Strecken innerhalb eines Segments werden summiert; ein neues Segment
    (Pause mit ausgeschaltetem GPS) zaehlt nicht als Luftlinie mit.
    """
    points = 0
    km = 0.0
    first_t = last_t = None
    prev = None
    readable = True
    try:
        for event, el in ET.iterparse(str(path), events=("start", "end")):
            tag = _local(el.tag)
            if event == "start":
                if tag in ("trkseg", "rte"):
                    prev = None
                continue
            if tag in ("trkpt", "rtept"):
                try:
                    pt = (float(el.get("lat")), float(el.get("lon")))
                except (TypeError, ValueError):
                    el.clear()
                    continue
                points += 1
                if prev is not None:
                    km += _haversine_km(prev, pt)
                prev = pt
                for child in el:
                    if _local(child.tag) == "time":
                        t = _parse_time(child.text)
                        if t is not None:
                            if first_t is None:
                                first_t = t
                            last_t = t
                        break
                el.clear()
    except (ET.ParseError, OSError) as e:
        readable = False
        logger.debug("GPX nicht lesbar: %s: %s", path.name, e)

    duration = None
    if first_t is not None and last_t is not None:
        try:
            duration = max(0, int((last_t - first_t).total_seconds()))
        except TypeError:          # naive gegen aware gemischt
            duration = None
    return {
        "readable": readable,
        "points": points,
        "km": round(km, 2),
        "duration_s": duration,
        "start": first_t.isoformat() if first_t else None,
    }


def stub_reason(stats: dict) -> Optional[str]:
    """Warum ein Stummel — oder None. Reihenfolge = was man zuerst wissen will."""
    if not stats["readable"]:
        return "unlesbar"
    if stats["points"] < STUB_MIN_POINTS:
        return "punkte"
    if stats["km"] < STUB_MIN_KM:
        return "strecke"
    if stats["duration_s"] is not None and stats["duration_s"] < STUB_MIN_SEC:
        return "dauer"
    return None


def _fmt_duration(sec: Optional[int]) -> Optional[str]:
    if sec is None:
        return None
    h, rest = divmod(sec, 3600)
    return f"{h}:{rest // 60:02d} h"


def parse_name(filename: str) -> Tuple[str, str, Optional[str]]:
    """(Datum, Sport-Schluessel, Titel) aus dem Namen.

    Alte Namen tragen den Sport (`2022-05-12_cycle.gpx`), neue einen Titel
    (`2024-05-01_Gardasee.gpx`) oder nichts. Ein angehaengtes `_1` ist der
    Kollisionszaehler und gehoert zu keinem von beiden.
    """
    stem = filename[:-4] if filename.lower().endswith(".gpx") else filename
    m = _DATE_RE.match(stem)
    date = m.group(1) if m else ""
    rest = stem[len(date):] if date else stem
    rest = re.sub(r"_\d+$", "", rest).lstrip("_- ")
    if not rest:
        return date, "", None
    if rest in SPORT_LABELS:
        return date, rest, None
    return date, "", rest


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------

# Der Cache liegt zusaetzlich auf der Platte (/data/tours-cache.json):
# Jede GPX komplett zu lesen kostet bei einigen hundert Huawei-Dateien auf
# einer NAS spuerbar Zeit, und ohne Datei zahlte man das nach jedem
# Neustart beim ersten Aufruf erneut.
_cache: Dict[str, dict] = {}
_cache_lock = threading.Lock()
_cache_loaded = False
_cache_dirty = False
_CACHE_VERSION = 1


def _cache_file() -> Path:
    import config
    return Path(config.USERS_JSON_PATH).parent / "tours-cache.json"


def _cache_key(name: str, st) -> str:
    return f"{name}|{st.st_size}|{st.st_mtime_ns}"


def _load_cache() -> None:
    global _cache_loaded
    with _cache_lock:
        if _cache_loaded:
            return
        _cache_loaded = True
        try:
            d = json.loads(_cache_file().read_text(encoding="utf-8"))
            if d.get("version") == _CACHE_VERSION:
                _cache.update(d.get("entries", {}))
        except (OSError, ValueError):
            pass


def _save_cache(keep: set) -> None:
    """Nur Eintraege behalten, die es noch gibt — sonst waechst die Datei
    mit jeder geaenderten Tour."""
    global _cache_dirty
    with _cache_lock:
        stale = set(_cache) - keep
        if not _cache_dirty and not stale:
            return
        for k in stale:
            del _cache[k]
        data = {"version": _CACHE_VERSION, "entries": dict(_cache)}
        _cache_dirty = False
    try:
        f = _cache_file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(f)
    except OSError as e:
        logger.warning("Tour-Cache nicht gespeichert: %s", e)


def _stats_cached(path: Path, st) -> dict:
    global _cache_dirty
    _load_cache()
    key = _cache_key(path.name, st)
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit
    stats = track_stats(path)
    # Puls haben nur die alten Exporte im <desc>; die Punkte tragen ihn
    # in herstellereigenen Extensions, die hier niemand auswertet.
    desc = parse_gpx_meta(path)
    stats["hr_avg"] = desc["hr_avg"]
    stats["hr_max"] = desc["hr_max"]
    with _cache_lock:
        _cache[key] = stats
        _cache_dirty = True
    return stats


def _folders(base: Path) -> List[Path]:
    try:
        return [d for d in sorted(base.iterdir())
                if d.is_dir()
                and not d.name.startswith((".", "@"))
                and d.name != "#recycle"]
    except OSError:
        return []


def usage(base: Path) -> Dict[Tuple[str, str], List[dict]]:
    """(Ordner, Datei) → Alben, deren Tour-Element darauf zeigt.

    Der Ort eines Elements ist `source_album` oder der Ordner seiner
    album.json — dieselbe Aufloesung wie im Zeitstrahl-Index und in
    `retention.find_dangling`.
    """
    used: Dict[Tuple[str, str], List[dict]] = {}
    for d in _folders(base):
        aj = d / "album.json"
        if not aj.is_file():
            continue
        try:
            data = json.loads(aj.read_text(encoding="utf-8"))
        except Exception:
            continue
        title = (data.get("meta") or {}).get("title")
        for elem in data.get("elements", []):
            if elem.get("type") != "tour" or not elem.get("file"):
                continue
            ort = elem.get("source_album") or d.name
            lst = used.setdefault((ort, elem["file"]), [])
            if not any(u["album"] == d.name for u in lst):
                lst.append({"album": d.name, "title": title})
    return used


def entry(path: Path, kind: str, used_in: List[dict]) -> dict:
    st = path.stat()
    stats = _stats_cached(path, st)
    date, sport, title = parse_name(path.name)
    reason = stub_reason(stats)
    return {
        "filename":   path.name,
        "folder":     path.parent.name,
        "kind":       kind,
        "date":       date,
        # `sport` und `label` sind IMMER Text, nie null: Die App liest die
        # Liste in `TourListEntry(label: String = "", sport: String = "")`
        # — ein null dort laesst das Einlesen der GANZEN Liste scheitern.
        # `label` ist, was die App als Namen zeigt: Sport, sonst Titel.
        "sport":      sport,
        "label":      SPORT_LABELS.get(sport) or title or "",
        "title":      title,
        "size_kb":    round(st.st_size / 1024, 1),
        "km":         stats["km"],
        "dist":       f"{stats['km']:.1f}" if stats["points"] else None,
        "duration_s": stats["duration_s"],
        "duration":   _fmt_duration(stats["duration_s"]),
        "points":     stats["points"],
        "start":      stats["start"],
        "hr_avg":     stats["hr_avg"],
        "hr_max":     stats["hr_max"],
        "used_in":    used_in,
        "stub":       reason,
    }


def list_tours(base: Path) -> List[dict]:
    """Alle GPX eine Ebene unter `base`, neueste zuerst."""
    used = usage(base)
    out = []
    keys = set()
    for d in _folders(base):
        kind = folder_kind(d.name, d)
        try:
            files = [f for f in d.iterdir()
                     if f.is_file() and f.suffix.lower() == ".gpx"
                     and not f.name.startswith(".")]
        except OSError:
            continue
        for f in files:
            try:
                out.append(entry(f, kind, used.get((d.name, f.name), [])))
                keys.add(_cache_key(f.name, f.stat()))
            except OSError as e:
                logger.warning("Tour nicht lesbar: %s/%s: %s", d.name, f.name, e)
    _save_cache(keys)
    out.sort(key=lambda t: (t["date"], t["filename"]), reverse=True)
    return out
