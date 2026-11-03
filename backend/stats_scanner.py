"""
MPD Stats – EXIF scanner & cache logic
My Photo Diary · v2.0 · 2025-03-25

Two-stage cache per space:
  Stage 1: <album>/.mpd_stats.json
  Stage 2: <photo_base>/mpd_stats_global.json
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from core.media_types import PHOTO_EXTS as _PHOTO_EXTS

logger = logging.getLogger(__name__)

STATS_CACHE_FILE  = ".mpd_stats.json"
GLOBAL_CACHE_FILE = "mpd_stats_global.json"

_SEASONS = {
    1: "Winter", 2: "Winter",
    3: "Frühling", 4: "Frühling", 5: "Frühling",
    6: "Sommer", 7: "Sommer", 8: "Sommer",
    9: "Herbst", 10: "Herbst", 11: "Herbst",
    12: "Winter",
}

# ---------------------------------------------------------------------------
# Normalize device name
# ---------------------------------------------------------------------------

_DEVICE_NAMES = {
    # Samsung Galaxy
    "SAMSUNG SM-G900F": "Samsung Galaxy S5",
    "SAMSUNG SM-G901F": "Samsung Galaxy S5",
    "SAMSUNG SM-G920F": "Samsung Galaxy S6",
    "SAMSUNG SM-G925F": "Samsung Galaxy S6 Edge",
    "SAMSUNG SM-G930F": "Samsung Galaxy S7",
    "SAMSUNG SM-G935F": "Samsung Galaxy S7 Edge",
    "SAMSUNG SM-G950F": "Samsung Galaxy S8",
    "SAMSUNG SM-G955F": "Samsung Galaxy S8+",
    "SAMSUNG SM-G960F": "Samsung Galaxy S9",
    "SAMSUNG SM-G965F": "Samsung Galaxy S9+",
    "SAMSUNG SM-G973F": "Samsung Galaxy S10",
    "SAMSUNG SM-G975F": "Samsung Galaxy S10+",
    "SAMSUNG SM-G980F": "Samsung Galaxy S20",
    "SAMSUNG SM-G988B": "Samsung Galaxy S20 Ultra",
    "SAMSUNG SM-G991B": "Samsung Galaxy S21",
    "SAMSUNG SM-G998B": "Samsung Galaxy S21 Ultra",
    "SAMSUNG SM-S901B": "Samsung Galaxy S22",
    "SAMSUNG SM-S918B": "Samsung Galaxy S23 Ultra",
    "SAMSUNG GT-I9300": "Samsung Galaxy S3",
    "SAMSUNG GT-I9301": "Samsung Galaxy S3 Neo",
    "SAMSUNG GT-I9505": "Samsung Galaxy S4",
    "SAMSUNG GT-N5110": "Samsung Galaxy Note 8.0",
    "SAMSUNG SM-T815" : "Samsung Galaxy Tab S2",
    "SAMSUNG SM-T813" : "Samsung Galaxy Tab S2",
    # Sony Ericsson / Sony
    "SONY ERICSSON D750I"  : "Sony Ericsson D750i",
    "SONY ERICSSON K800I"  : "Sony Ericsson K800i",
    "SONY ERICSSON K750I"  : "Sony Ericsson K750i",
    "SONY ERICSSON W800I"  : "Sony Ericsson W800i",
    "SONY CYBERSHOT"       : "Sony Cybershot",
    # Nokia
    "NOKIA N900"  : "Nokia N900",
    "NOKIA N95"   : "Nokia N95",
    "NOKIA N73"   : "Nokia N73",
    # Huawei
    "HUAWEI EML-L29": "Huawei P20 Pro",
    "HUAWEI CLT-L29": "Huawei P20 Pro",
    "HUAWEI VOG-L29": "Huawei P30 Pro",
    # Canon
    "CANON POWERSHOT A75"   : "Canon PowerShot A75",
    "CANON POWERSHOT A50"   : "Canon PowerShot A50",
    "CANON DIGITAL IXUS 60" : "Canon IXUS 60",
    "CANON DIGITAL IXUS 400": "Canon IXUS 400",
    "CANON INC. CANON CAMERA USB": "Canon (USB)",
    # Nikon
    "NIKON COOLPIX L21" : "Nikon Coolpix L21",
    "NIKON COOLPIX P510": "Nikon Coolpix P510",
    "NIKON COOLPIX S200": "Nikon Coolpix S200",
    # Panasonic
    "PANASONIC DMC-FS10": "Panasonic Lumix FS10",
    "PANASONIC DMC-FZ62": "Panasonic Lumix FZ62",
    # Samsung Techwin
    "SAMSUNG TECHWIN <DIGIMAX V700 / KENOX V10 / DIGIMAX V10 >": "Samsung Digimax V700",
    # Brother (Scanner)
    "BROTHER DCP-9022CDW": "Brother DCP-9022CDW (Scanner)",
    # Rollei
    "ROLLEI COMPACTLINE 424": "Rollei Compactline 424",
    # Sony
    "SONY C6603": "Sony Xperia Z",
}


def _map_device_name(raw: str) -> str:
    """Maps raw EXIF device name to a readable brand name."""
    upper = raw.strip().upper()
    return _DEVICE_NAMES.get(upper, raw.strip())


def _normalize_device(make: str, model: str) -> str:
    make  = make.strip()
    model = model.strip()
    if not make and not model:
        return ""
    if make and model:
        device = model if model.upper().startswith(make.upper()) else f"{make} {model}"
    else:
        device = model or make
    raw = device.strip().upper()
    return _map_device_name(raw)


# ---------------------------------------------------------------------------
# EXIF extraction
# ---------------------------------------------------------------------------

def _extract_stats_exif(image_path: Path) -> dict:
    file_size = 0
    try:
        file_size = image_path.stat().st_size
    except Exception:
        pass

    # Aufräumen 03.09.2026: der exifread-Zweig ist raus — die Bibliothek
    # war im Container nie installiert (fehlt in requirements.txt), gelaufen
    # ist immer nur der Pillow-Pfad.
    try:
        result = _parse_pillow(image_path)
        result["file_size"] = file_size
        return result
    except Exception as e:
        logger.debug(f"EXIF {image_path.name}: {e}")
        return {"file_size": file_size}


def _parse_pillow(image_path: Path) -> dict:
    try:
        from PIL import Image
        from PIL.ExifTags import TAGS, GPSTAGS

        img      = Image.open(image_path)
        exif_raw = img._getexif()
        if not exif_raw:
            return {}

        exif   = {TAGS.get(tag, tag): value for tag, value in exif_raw.items()}
        result = {}

        for key in ("DateTimeOriginal", "DateTime"):
            if key in exif:
                try:
                    dt = datetime.strptime(str(exif[key]), "%Y:%m:%d %H:%M:%S")
                    result.update({
                        "date"   : dt.strftime("%Y-%m-%d"),
                        "year"   : dt.year,
                        "month"  : dt.month,
                        "day"    : dt.day,
                        "weekday": dt.weekday(),
                        "week"   : dt.isocalendar()[1],
                        "season" : _SEASONS.get(dt.month, ""),
                        "hour"   : dt.hour,
                    })
                except ValueError:
                    pass
                break

        make  = str(exif.get("Make",  "")).strip()
        model = str(exif.get("Model", "")).strip()
        dev   = _normalize_device(make, model)
        if dev:
            result["device"] = dev

        if "GPSInfo" in exif:
            gps_raw = {GPSTAGS.get(t, t): v for t, v in exif["GPSInfo"].items()}

            def dms(dms_val, ref):
                def r(x):
                    return x.numerator / x.denominator if hasattr(x, "numerator") \
                        else (x[0]/x[1] if isinstance(x, tuple) else float(x))
                d, m, s = [r(x) for x in dms_val]
                val = d + m/60 + s/3600
                return -val if ref in ("S", "W") else val

            if "GPSLatitude" in gps_raw and "GPSLongitude" in gps_raw:
                result["has_gps"] = True
                result["lat"] = round(dms(gps_raw["GPSLatitude"],
                                          gps_raw.get("GPSLatitudeRef", "N")), 4)
                result["lon"] = round(dms(gps_raw["GPSLongitude"],
                                          gps_raw.get("GPSLongitudeRef", "E")), 4)
            else:
                result["has_gps"] = False
        else:
            result["has_gps"] = False

        w = exif.get("ExifImageWidth")  or (img.width  if img else None)
        h = exif.get("ExifImageLength") or (img.height if img else None)
        if w and h:
            result["width"]  = int(w)
            result["height"] = int(h)

        return result
    except Exception as e:
        logger.debug(f"Pillow {image_path.name}: {e}")
        return {}


# ---------------------------------------------------------------------------
# Album-level cache (stage 1)
# ---------------------------------------------------------------------------

def _album_cache_path(album_dir: Path) -> Path:
    return album_dir / STATS_CACHE_FILE


def album_inventory(album_dir: Path) -> tuple:
    """Fotobestand eines Albums als (Anzahl, Gesamtbytes).

    Bewusst NICHT der Zeitstempel von album.json oder des Ordners: scan_album
    liest die Bilddateien im Ordner, nicht das PDX. Beim Speichern eines
    Textes wird album.json neu geschrieben (Tmp-Datei + Rename, dazu
    .mpd_backups/) — das aendert beide Zeitstempel, ohne dass sich ein
    einziges Foto geaendert haette. Mit der alten Regel galt der Cache danach
    als veraltet, und die komplette Bibliothek wurde neu EXIF-gelesen.

    Anzahl und Gesamtgroesse erkennen hinzugefuegte, geloeschte und ersetzte
    Fotos. Eine EXIF-Aenderung bei exakt gleicher Dateigroesse entginge der
    Pruefung — der Foto-Editor schreibt die Datei jedoch neu, wodurch sich
    die Groesse praktisch immer aendert."""
    count = 0
    total = 0
    try:
        with os.scandir(album_dir) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                if os.path.splitext(entry.name)[1].lower() not in _PHOTO_EXTS:
                    continue
                count += 1
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        return (0, 0)
    return (count, total)


def _cache_inventory(cache: dict) -> tuple:
    """Derselbe Wert, rekonstruiert aus einem Stufe-1-Cache. Moeglich, weil
    dort je Foto `file` und `file_size` stehen — deshalb braucht die
    Umstellung keinen einmaligen Komplett-Rescan."""
    photos = cache.get("photos", []) or []
    return (len(photos), sum((p.get("file_size") or 0) for p in photos))


def _album_cache_valid(album_dir: Path) -> bool:
    cache_path = _album_cache_path(album_dir)
    if not cache_path.exists():
        return False
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        return False
    return _cache_inventory(cache) == album_inventory(album_dir)


def scan_album(album_dir: Path, album_name: str, progress_callback=None) -> dict:
    photos = []
    for photo_path in sorted(
        [f for f in album_dir.iterdir() if f.suffix.lower() in _PHOTO_EXTS],
        key=lambda f: f.name
    ):
        if progress_callback:
            progress_callback(photo_path.name)
        photos.append({"file": photo_path.name, **_extract_stats_exif(photo_path)})

    cache = {
        "album"      : album_name,
        "photo_count": len(photos),
        "scanned_at" : datetime.now().isoformat(),
        "photos"     : photos,
    }
    with open(_album_cache_path(album_dir), "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))
    logger.info(f"Album cache: {album_name} ({len(photos)} photos)")
    return cache


def load_or_scan_album(album_dir: Path, album_name: str, progress_callback=None) -> dict:
    if _album_cache_valid(album_dir):
        try:
            with open(_album_cache_path(album_dir), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Cache read error {album_name}: {e} – rescanning")
    return scan_album(album_dir, album_name, progress_callback)


# ---------------------------------------------------------------------------
# Global aggregate cache (stage 2)
# ---------------------------------------------------------------------------

def _global_cache_path(photo_base: Path) -> Path:
    cache_dir = photo_base / ".mpd_cache"
    cache_dir.mkdir(exist_ok=True)
    return cache_dir / GLOBAL_CACHE_FILE


def _global_cache_valid(photo_base: Path, album_dirs: list) -> bool:
    """Ist der globale Cache noch aktuell?

    Verglichen wird der beim Aggregieren festgehaltene Fotobestand je Album
    gegen den heutigen Stand auf der Platte. Das kostet einen scandir je
    Album, ohne eine einzige Datei zu oeffnen, und ist unabhaengig davon,
    wie oft album.json geschrieben wird.

    Ein Cache aus der Zeit vor dieser Umstellung hat kein `inventory` und
    gilt als veraltet. Der folgende Scan liest deswegen aber nicht alles
    neu: unveraenderte Alben liefern ihren Stufe-1-Cache, nur der
    Aggregatschritt laeuft erneut."""
    gc = _global_cache_path(photo_base)
    if not gc.exists():
        return False
    try:
        with open(gc, "r", encoding="utf-8") as f:
            stored = json.load(f).get("inventory")
    except Exception:
        return False
    if not isinstance(stored, dict):
        return False

    current = {d.name: list(album_inventory(d)) for d in album_dirs}
    if set(stored) != set(current):
        return False
    for name, inv in current.items():
        if list(stored.get(name) or []) != inv:
            return False
    return True


def aggregate_global_cache(photo_base: Path, album_caches: list) -> dict:
    photos_per_year_month = {}
    photos_per_year_week  = {}
    photos_per_year       = {}
    photos_per_month      = {}
    season_counts         = {}
    weekday_counts        = {i: 0 for i in range(7)}
    hour_counts           = {i: 0 for i in range(24)}
    devices               = {}
    device_years          = {}
    gps_per_year          = {}
    filesize_per_year     = {}
    total_size_bytes      = 0
    size_per_year         = {}
    albums_summary        = []
    total = 0

    for album_cache in album_caches:
        album_total_size = 0
        for photo in album_cache.get("photos", []):
            total  += 1
            year    = photo.get("year")
            month   = photo.get("month")
            week    = photo.get("week")
            weekday = photo.get("weekday")
            season  = photo.get("season", "")
            hour    = photo.get("hour")
            device  = photo.get("device", "")
            has_gps = photo.get("has_gps", False)
            fsize   = photo.get("file_size", 0)

            if year:
                photos_per_year[year] = photos_per_year.get(year, 0) + 1

                if month:
                    if year not in photos_per_year_month:
                        photos_per_year_month[year] = {}
                    photos_per_year_month[year][month] = \
                        photos_per_year_month[year].get(month, 0) + 1
                    photos_per_month[month] = photos_per_month.get(month, 0) + 1

                if week is not None and weekday is not None:
                    if year not in photos_per_year_week:
                        photos_per_year_week[year] = {}
                    key = f"{week}_{weekday}"
                    photos_per_year_week[year][key] = \
                        photos_per_year_week[year].get(key, 0) + 1

                if year not in gps_per_year:
                    gps_per_year[year] = {"total": 0, "with_gps": 0}
                gps_per_year[year]["total"] += 1
                if has_gps:
                    gps_per_year[year]["with_gps"] += 1

                if fsize and fsize > 0:
                    total_size_bytes += fsize
                    if year not in filesize_per_year:
                        filesize_per_year[year] = []
                    filesize_per_year[year].append(fsize)
                    size_per_year[year] = size_per_year.get(year, 0) + fsize

            if season:
                season_counts[season] = season_counts.get(season, 0) + 1

            if weekday is not None:
                weekday_counts[weekday] = weekday_counts.get(weekday, 0) + 1

            if hour is not None:
                hour_counts[hour] = hour_counts.get(hour, 0) + 1

            if device:
                devices[device] = devices.get(device, 0) + 1
                if device not in device_years:
                    device_years[device] = {"first": year or 9999, "last": year or 0}
                elif year:
                    if year < device_years[device]["first"]:
                        device_years[device]["first"] = year
                    if year > device_years[device]["last"]:
                        device_years[device]["last"] = year

            album_total_size += photo.get("file_size", 0) or 0

        albums_summary.append({
            "name"          : album_cache.get("album", ""),
            "photo_count"   : album_cache.get("photo_count", 0),
            "total_size_mb" : round(album_total_size / 1024 / 1024, 2),
        })

    gps_coverage = {
        year: round(v["with_gps"] / v["total"] * 100, 1) if v["total"] else 0
        for year, v in gps_per_year.items()
    }

    avg_filesize_kb = {
        year: round(sum(sizes) / len(sizes) / 1024 / 1024, 2)
        for year, sizes in filesize_per_year.items() if sizes
    }

    total_size_mb_per_year = {
        year: round(size_per_year[year] / 1024 / 1024, 2)
        for year in size_per_year
    }

    device_timeline = [
        {
            "device": d,
            "count" : cnt,
            "first" : device_years.get(d, {}).get("first", 0),
            "last"  : device_years.get(d, {}).get("last",  0),
        }
        for d, cnt in sorted(devices.items(), key=lambda x: -x[1])
    ]

    global_data = {
        "version"                 : "2.0",
        "generated_at"            : datetime.now().isoformat(),
        "total_photos"            : total,
        "year_range"              : [
            min(photos_per_year) if photos_per_year else 0,
            max(photos_per_year) if photos_per_year else 0,
        ],
        "photos_per_year"         : photos_per_year,
        "photos_per_year_month"   : photos_per_year_month,
        "photos_per_year_week"    : photos_per_year_week,
        "photos_per_month"        : photos_per_month,
        "season_counts"           : season_counts,
        "weekday_counts"          : weekday_counts,
        "hour_counts"             : hour_counts,
        "devices"                 : dict(sorted(devices.items(), key=lambda x: -x[1])),
        "device_timeline"         : device_timeline,
        "gps_coverage_pct"        : gps_coverage,
        "avg_filesize_mb_per_year": avg_filesize_kb,
        "total_size_mb"           : round(total_size_bytes / 1024 / 1024, 2),
        "total_size_mb_per_year"  : total_size_mb_per_year,
        "albums_summary"          : sorted(albums_summary, key=lambda x: -x["photo_count"]),
        # Fotobestand je Album zum Zeitpunkt des Scans — Grundlage der
        # Gueltigkeitspruefung in _global_cache_valid.
        "inventory"               : {
            c.get("album", ""): list(_cache_inventory(c)) for c in album_caches
        },
    }

    with open(_global_cache_path(photo_base), "w", encoding="utf-8") as f:
        json.dump(global_data, f, ensure_ascii=False, separators=(",", ":"))

    logger.info(f"Global cache: {total} photos, {len(photos_per_year)} years ({photo_base.name})")
    return global_data


# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------

def run_full_scan(photo_base: Path, progress_callback=None) -> dict:
    album_dirs = sorted([
        d for d in photo_base.iterdir()
        if d.is_dir() and (d / "album.json").exists()
    ])
    album_caches = []
    for idx, album_dir in enumerate(album_dirs):
        album_name = album_dir.name

        def _cb(photo_name, _idx=idx, _name=album_name):
            if progress_callback:
                progress_callback(_name, _idx + 1, len(album_dirs), photo_name)

        album_caches.append(load_or_scan_album(album_dir, album_name, _cb))

    return aggregate_global_cache(photo_base, album_caches)


def invalidate_album_cache(album_dir: Path):
    cp = _album_cache_path(album_dir)
    if cp.exists():
        cp.unlink()
        logger.info(f"Album cache invalidated: {album_dir.name}")


def invalidate_global_cache(photo_base: Path):
    gc = _global_cache_path(photo_base)
    if gc.exists():
        gc.unlink()
        logger.info(f"Global cache deleted: {photo_base.name}")
