"""
core/trails_timeline.py
Google-Zeitachse direkt einlesen (Handy-Format, `semanticSegments`).

Warum direkt und nicht über Dawarich: der Abgleich am 05.09.2026 hat
gezeigt, dass Dawarich beim Import im Frühjahr 820 Besuche und 3.263
Pfadpunkte fallen gelassen hat. Unser Weg über den Dawarich-Abzug war
sauber, die Quelle war es nicht. Die Originaldatei ist vollständig,
klein und liegt beim Nutzer — also lesen wir sie selbst.

Aufbau der Datei (Export vom Handy, seit ~2024):
- `semanticSegments[]` mit `startTime`/`endTime` und je nach Art
  `visit`, `activity`, `timelinePath` oder `timelineMemory`.
- `rawSignals` und `userLocationProfile` gibt es, waren im geprüften
  Export aber leer. Sie werden gezählt, nicht gedeutet.

Eigenheiten, die hier behandelt werden:
- **Zeiten sind minutengenau.** Mehrere Pfadpunkte tragen dieselbe
  Minute. Sie werden in Segmentreihenfolge auf die Sekunden verteilt,
  die Originalzeit bleibt in `raw`. Ohne das fielen sie über den
  Schlüssel (source, device, tst) zusammen.
- **Ein Schlüsselraum je Segment** (`device = path:<segment-start>`):
  der Export enthält für dieselben Zeitfenster mehrere Segmente mit
  abweichenden Wegen. Beide Fassungen bleiben erhalten.
- **Verschachtelte Besuche** (`hierarchyLevel > 0`) teilen den Start mit
  dem übergeordneten → eigene Quelle `google:h<n>`.
- **Reisen** (`timelineMemory`) werden unverändert als Segment abgelegt,
  nicht gedeutet. Was daraus wird, entscheidet die Ansicht später.
"""

import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from core import trails_store

logger = logging.getLogger(__name__)

_LATLNG_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*°?\s*,\s*(-?\d+(?:\.\d+)?)")

_STAPEL = 20000          # Punkte je Schreibvorgang


def _iso_ts(s):
    """ISO-8601 → (unix, tz_offset_minuten)."""
    if not s or not isinstance(s, str):
        return None, None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    off = dt.utcoffset()
    return int(dt.timestamp()), int(off.total_seconds() // 60) if off else None


def _latlng(v):
    """'geo:53.6,10.2', '53.6°, 10.2°' oder {'latLng': …} → (lat, lon)."""
    if isinstance(v, dict):
        v = v.get("latLng") or v.get("latlng") or v.get("point") or ""
    if not isinstance(v, str):
        return None, None
    m = _LATLNG_RE.search(v)
    return (float(m.group(1)), float(m.group(2))) if m else (None, None)


def _num(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _tz(seg, geparst):
    v = seg.get("startTimeTimezoneUtcOffsetMinutes")
    return int(v) if isinstance(v, (int, float)) else geparst


def _pfadzeiten(pfad):
    """Zeiten der Pfadeinträge; gleiche Sekunde → auf Sekunden verteilt.
    Rückgabe: Liste (eintrag, tst) in Segmentreihenfolge."""
    roh = []
    for e in pfad:
        if isinstance(e, dict):
            roh.append((e, _iso_ts(e.get("time"))[0]))
    zaehler = Counter(t for _, t in roh if t is not None)
    lauf: Counter = Counter()
    out = []
    for e, t in roh:
        if t is None:
            continue
        if zaehler[t] > 1:
            versatz = min(lauf[t], 59)
            lauf[t] += 1
            t = t + versatz
        out.append((e, t))
    return out


def lesen(pfad: Path) -> dict:
    """Datei einlesen und in Store-Zeilen übersetzen. Schreibt nichts.

    Rückgabe: {"punkte": [...], "besuche": [...], "wege": [...],
               "segmente": [...], "zahlen": {...}}"""
    with open(pfad, encoding="utf-8") as f:
        daten = json.load(f)
    segmente_roh = daten.get("semanticSegments")
    if not isinstance(segmente_roh, list):
        raise ValueError("Kein 'semanticSegments' in der Datei — "
                         "ist das eine Google-Zeitachse?")

    punkte, besuche, wege, segmente = [], [], [], []
    z = Counter()

    for seg in segmente_roh:
        if not isinstance(seg, dict):
            z["unlesbar"] += 1
            continue
        start_ts, tz_p = _iso_ts(seg.get("startTime"))
        end_ts, _ = _iso_ts(seg.get("endTime"))
        tz = _tz(seg, tz_p)
        if start_ts is None:
            z["ohne_zeit"] += 1
            continue
        end_ts = end_ts or start_ts

        besuch = seg.get("visit")
        weg = seg.get("activity")
        pfad = seg.get("timelinePath")
        reise = seg.get("timelineMemory")

        if isinstance(besuch, dict):
            ebene = int(besuch.get("hierarchyLevel") or 0)
            quelle = "google" if not ebene else f"google:h{ebene}"
            kandidat = besuch.get("topCandidate") or {}
            lat, lon = _latlng(kandidat.get("placeLocation") or besuch.get("placeLocation"))
            besuche.append({
                "source": quelle, "start_ts": start_ts, "end_ts": end_ts,
                "tz_offset": tz, "lat": lat, "lon": lon,
                "place_ref": kandidat.get("placeId") or besuch.get("placeId"),
                "place_name": None,
                "semantic": kandidat.get("semanticType") or besuch.get("semanticType"),
                "probability": _num(besuch.get("probability")),
                "raw": seg})
            if lat is not None:
                punkte.append({"source": quelle, "device": "visit", "tst": start_ts,
                               "tz_offset": tz, "lat": lat, "lon": lon,
                               "trigger": "visit", "raw": seg})
            z[f"besuche_ebene{ebene}"] += 1

        elif isinstance(weg, dict):
            s_lat, s_lon = _latlng(weg.get("start"))
            e_lat, e_lon = _latlng(weg.get("end"))
            kandidat = weg.get("topCandidate") or {}
            wege.append({
                "source": "google", "start_ts": start_ts, "end_ts": end_ts,
                "tz_offset": tz, "start_lat": s_lat, "start_lon": s_lon,
                "end_lat": e_lat, "end_lon": e_lon,
                "distance_m": _num(weg.get("distanceMeters")),
                "type": kandidat.get("type") or weg.get("type"),
                "probability": _num(kandidat.get("probability") or weg.get("probability")),
                "raw": seg})
            for wann, plat, plon in ((start_ts, s_lat, s_lon), (end_ts, e_lat, e_lon)):
                if plat is not None:
                    punkte.append({"source": "google", "device": "activity", "tst": wann,
                                   "tz_offset": tz, "lat": plat, "lon": plon,
                                   "trigger": "activity", "raw": seg})
            z["wege"] += 1

        elif isinstance(pfad, list):
            segmente.append({"source": "google", "kind": "timelinePath",
                             "start_ts": start_ts, "end_ts": end_ts,
                             "tz_offset": tz, "raw": seg})
            geraet = f"path:{start_ts}"
            for eintrag, tst in _pfadzeiten(pfad):
                lat, lon = _latlng(eintrag.get("point"))
                if lat is None:
                    z["pfadpunkt_ohne_ort"] += 1
                    continue
                punkte.append({"source": "google", "device": geraet, "tst": tst,
                               "tz_offset": tz, "lat": lat, "lon": lon,
                               "trigger": "path", "raw": eintrag})
                z["pfadpunkte"] += 1
            z["pfade"] += 1

        elif isinstance(reise, dict):
            segmente.append({"source": "google", "kind": "trip",
                             "start_ts": start_ts, "end_ts": end_ts,
                             "tz_offset": tz, "raw": seg})
            z["reisen"] += 1

        else:
            z["unbekannt"] += 1

    z["segmente_gelesen"] = len(segmente_roh)
    for name in ("rawSignals", "userLocationProfile"):
        wert = daten.get(name)
        if isinstance(wert, list):
            z[f"{name}_eintraege"] = len(wert)
        elif isinstance(wert, dict) and wert:
            z[f"{name}_felder"] = len(wert)

    return {"punkte": punkte, "besuche": besuche, "wege": wege,
            "segmente": segmente, "zahlen": dict(z)}


def importieren(user: str, pfad: Path, *, trocken: bool = True,
                ersetzen: bool = True) -> dict:
    """Zeitachse einlesen und schreiben.

    `trocken` zählt nur. `ersetzen` löscht den bisherigen Google-Bestand
    (Präfix, trifft auch `google:h1`), bevor geschrieben wird — sonst
    stünde der alte, unvollständige Satz daneben."""
    gelesen = lesen(pfad)
    ergebnis = {"datei": str(pfad), "trocken": trocken, "ersetzen": ersetzen,
                "gelesen": gelesen["zahlen"]}
    if trocken:
        ergebnis["wuerde_schreiben"] = {
            "punkte": len(gelesen["punkte"]), "besuche": len(gelesen["besuche"]),
            "wege": len(gelesen["wege"]), "segmente": len(gelesen["segmente"])}
        return ergebnis

    if ersetzen:
        ergebnis["geloescht"] = trails_store.delete_source(user, "google")

    geschrieben = Counter()
    stapel = gelesen["punkte"]
    for i in range(0, len(stapel), _STAPEL):
        geschrieben["punkte"] += trails_store.insert_points(user, stapel[i:i + _STAPEL])
    geschrieben["besuche"] = trails_store.insert_visits(user, gelesen["besuche"])
    geschrieben["wege"] = trails_store.insert_activities(user, gelesen["wege"])
    geschrieben["segmente"] = trails_store.insert_segments(user, gelesen["segmente"])
    ergebnis["geschrieben"] = dict(geschrieben)
    logger.info("Zeitachse importiert %s: %s", user, ergebnis["geschrieben"])
    return ergebnis
