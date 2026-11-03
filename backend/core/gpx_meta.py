"""
core/gpx_meta.py — Shared GPX parsing helpers for tours.py + trails.py

Both routers list .gpx files from a directory and turn each into a
list entry with sport label, date, distance, duration, HR. The parsing
is identical, only the directory and the response key differ.
"""

import re
from pathlib import Path

SPORT_LABELS = {
    "cycle":    "🚴 Radtour",
    "walk":     "🚶 Wanderung",
    "hike":     "🥾 Wanderung",
    "run":      "🏃 Lauf",
    "sport5":   "⭐ sport5",
    "sport282": "⭐ sport282",
    "sport118": "⭐ sport118",
    "sport2":   "⭐ sport2",
}


def parse_gpx_meta(path: Path) -> dict:
    meta = {"dist": None, "duration": None, "hr_avg": None, "hr_max": None}
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
        desc = re.search(r'<desc>(.*?)</desc>', text)
        if desc:
            d = desc.group(1)
            m = re.search(r'Distanz:\s*([\d.,]+)\s*km', d)
            if m: meta["dist"] = m.group(1)
            m = re.search(r'Zeit:\s*([^|]+)', d)
            if m: meta["duration"] = m.group(1).strip()
            m = re.search(r'Ø HR:\s*(\d+)', d)
            if m: meta["hr_avg"] = m.group(1)
            m = re.search(r'Max HR:\s*(\d+)', d)
            if m: meta["hr_max"] = m.group(1)
    except Exception:
        pass
    return meta


def parse_filename(name: str) -> tuple[str, str]:
    stem = name.replace(".gpx", "")
    parts = stem.split("_", 1)
    date_str  = parts[0] if parts else ""
    sport_raw = parts[1] if len(parts) > 1 else "unknown"
    return date_str, sport_raw


def build_gpx_entry(path: Path) -> dict:
    """Full list-item dict for one .gpx file — same shape in tours + trails."""
    date_str, sport_raw = parse_filename(path.name)
    meta = parse_gpx_meta(path)
    sport_base = re.sub(r'_\d+$', '', sport_raw)
    return {
        "filename": path.name,
        "date":     date_str,
        "sport":    sport_raw,
        "label":    SPORT_LABELS.get(sport_base, f"⭐ {sport_base}"),
        "size_kb":  round(path.stat().st_size / 1024, 1),
        "dist":     meta["dist"],
        "duration": meta["duration"],
        "hr_avg":   meta["hr_avg"],
        "hr_max":   meta["hr_max"],
    }
