"""
stats_text.py – text statistics from PDX albums
My Photo Diary

Scans all album.json files and aggregates metadata
on text elements (count, words, chars, styles, per year).

Endpoint: GET /api/stats/text
Cache:    {photo_base}/.mpd_cache/mpd_stats_text.json
"""

import json
import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

TEXT_CACHE_FILE = "mpd_stats_text.json"
CACHE_SUBDIR    = ".mpd_cache"


def _text_cache_path(photo_base: Path) -> Path:
    cache_dir = photo_base / CACHE_SUBDIR
    cache_dir.mkdir(exist_ok=True)
    return cache_dir / TEXT_CACHE_FILE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _count_words(text):
    """Rough word count via whitespace split."""
    return len(text.split()) if text else 0


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

def scan_text_stats(photo_base):
    """
    Scans all album.json under photo_base and returns aggregated
    text statistics. Writes the result to mpd_stats_text.json.
    """
    album_dirs = []
    if photo_base and photo_base.exists():
        album_dirs = sorted([
            d for d in photo_base.iterdir()
            if d.is_dir() and (d / "album.json").exists()
        ])

    total_elements  = 0
    total_words     = 0
    total_chars     = 0
    total_albums_with_text = 0
    style_counts    = {"default": 0, "note": 0, "info": 0, "quote": 0, "hidden": 0}
    per_year        = {}   # str(year) → {elements, words}
    album_stats     = []

    for album_dir in album_dirs:
        try:
            with open(album_dir / "album.json", "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.debug("Text scan skipped '%s': %s", album_dir.name, e)
            continue

        meta     = data.get("meta", {})
        year     = meta.get("year", 0)
        title    = meta.get("title", album_dir.name)
        elements = data.get("elements", [])

        photo_count    = sum(1 for e in elements if e.get("type") == "photo")
        text_elements  = [e for e in elements if e.get("type") == "text"]

        if not text_elements:
            continue

        total_albums_with_text += 1
        album_words = 0
        album_chars = 0

        for elem in text_elements:
            text  = (elem.get("text") or "").strip()
            style = elem.get("style") or "default"
            words = _count_words(text)
            chars = len(text.replace(" ", "").replace("\n", "").replace("\r", ""))

            total_elements += 1
            total_words    += words
            total_chars    += chars
            album_words    += words
            album_chars    += chars

            if style in style_counts:
                style_counts[style] += 1
            else:
                style_counts["default"] += 1

            year_key = str(year) if year else "0"
            if year_key not in per_year:
                per_year[year_key] = {"elements": 0, "words": 0}
            per_year[year_key]["elements"] += 1
            per_year[year_key]["words"]    += words

        score = round(len(text_elements) / photo_count, 2) if photo_count > 0 else 0
        album_stats.append({
            "album"   : album_dir.name,
            "title"   : title,
            "year"    : year,
            "elements": len(text_elements),
            "words"   : album_words,
            "photos"  : photo_count,
            "score"   : score,
        })

    # Build top lists
    album_stats.sort(key=lambda x: -x["elements"])
    top_by_text  = album_stats[:15]

    # Diary score: only meaningful for albums with at least 5 photos
    top_by_score = sorted(
        [a for a in album_stats if a["photos"] >= 5],
        key=lambda x: -x["score"]
    )[:15]

    result = {
        "version"              : "1.1",
        "generated_at"         : datetime.now().isoformat(),
        # Stand der Quelle zum Zeitpunkt des Scans — Grundlage der
        # Gueltigkeitspruefung in text_cache_valid().
        "source"               : list(_source_fingerprint(photo_base)),
        "total_text_elements"  : total_elements,
        "total_words"          : total_words,
        "total_chars"          : total_chars,
        "total_albums_with_text": total_albums_with_text,
        "style_counts"         : style_counts,
        "per_year"             : dict(sorted(per_year.items())),
        "top_by_text"          : top_by_text,
        "top_by_score"         : top_by_score,
    }

    # Write cache
    cache_path = _text_cache_path(photo_base)
    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        logger.info(
            "Text cache: %d elements, %d words, %d albums → %s",
            total_elements, total_words, total_albums_with_text, cache_path
        )
    except Exception as e:
        logger.warning("Text cache write error: %s", e)

    return result


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def _source_fingerprint(photo_base):
    """Stand aller album.json eines Space als (Anzahl, neueste mtime).

    Fuer die Textstatistik ist das — anders als bei der Fotostatistik — das
    richtige Signal: scan_text_stats liest ausschliesslich album.json. Wird
    ein Text geaendert, aendert sich dessen mtime; kommt ein Album hinzu oder
    faellt weg, aendert sich die Anzahl.

    Die Fotostatistik darf diesen Wert ausdruecklich NICHT verwenden: sie
    liest die Bilddateien, und jedes Speichern eines Textes wuerde dort
    unnoetig die komplette EXIF-Auswertung ausloesen (siehe album_inventory
    in stats_scanner.py)."""
    if not photo_base or not Path(photo_base).exists():
        return (0, 0.0)
    count = 0
    newest = 0.0
    for d in Path(photo_base).iterdir():
        aj = d / "album.json"
        if not d.is_dir() or not aj.is_file():
            continue
        count += 1
        try:
            m = aj.stat().st_mtime
        except OSError:
            continue
        if m > newest:
            newest = m
    return (count, round(newest, 3))


def text_cache_valid(photo_base) -> bool:
    """Ist der Textcache noch aktuell?

    Frueher wurde hier nur geprueft, ob die Datei existiert — die Zahlen
    froren damit nach dem ersten Scan ein. `invalidate_text_cache` gab es
    zwar, wurde aber nirgends aufgerufen. Ein Cache ohne `source` stammt aus
    dieser Zeit und gilt als veraltet."""
    p = _text_cache_path(photo_base)
    if not p.exists():
        return False
    try:
        with open(p, "r", encoding="utf-8") as f:
            stored = json.load(f).get("source")
    except Exception:
        return False
    if not isinstance(stored, list) or len(stored) != 2:
        return False
    return list(_source_fingerprint(photo_base)) == [stored[0], stored[1]]


def load_text_cache(photo_base):
    """Loads mpd_stats_text.json; returns None if missing or stale."""
    p = _text_cache_path(photo_base)
    if not p.exists():
        return None
    if not text_cache_valid(photo_base):
        logger.info("Text-Cache veraltet (%s) — Neuberechnung noetig",
                    Path(photo_base).name)
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def compute_text_stats(photo_base):
    """Cache-first wrapper: loads cache if present, otherwise rescans."""
    cached = load_text_cache(photo_base)
    if cached:
        return cached
    return scan_text_stats(photo_base)
