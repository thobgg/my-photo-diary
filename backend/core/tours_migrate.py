"""
core/tours_migrate.py — Umzug der Touren aus shared/tours/ in die
Durchlauf-Ordner der Jahre (privat/docs/specs/TOURS.md §5)

Zwei Oberflaechen, ein Code: die Knoepfe auf /tours (Admin) und das
Skript `backend/scripts/tours_migrate.py` als Notausgang. Auf der NAS
laeuft MPD als Paket — ein Terminal gehoert nicht zum Ablauf.

    make_plan(base)  Probelauf, aendert nichts
    summarize(plan)  nur Zahlen und Fehlertexte, zum Weitergeben
    run(base, plan)  ausfuehren, jede Bewegung ins Protokoll
    undo(log)        einen Lauf rueckwaerts zurueckdrehen

Regeln je Datei in tours/:
  * Jahr = die ersten vier Zeichen des Namens (alle Touren beginnen mit
    dem Datum). Ohne Datum: bleibt liegen, wird gemeldet.
  * Zeigt ein Album per source_album="tours" auf die Datei: bleibt liegen,
    sonst liefe das Element ins Leere.
  * Liegt bytegleich schon in einem Albumordner oder im Ziel → Dublette,
    in den Papierkorb. Ohne Papierkorb bleibt sie liegen — geloescht wird
    beim Umzug nie.
  * Name im Ziel vergeben, Inhalt anders → _1, _2 …
  * Stummel werden gezaehlt, nicht angefasst.
  * Weicht das Datum im Namen vom ersten Trackpunkt ab (Ortszeit), wird
    es gemeldet — verschoben wird trotzdem nach dem Namen.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import config
from core import tours_index

_DATE_RE = re.compile(r"^(\d{4})-\d{2}-\d{2}")
_LOG_RE = re.compile(r"^tours-migrate-\d{8}-\d{6}\.jsonl$")


def log_dir() -> Path:
    return Path(config.USERS_JSON_PATH).parent / "tours-migrate"


# So lange bietet /tours „Letzten Umzug rueckgaengig" an. Danach waere der
# Knopf nur noch eine Falle: Wer nach Wochen drueckt, holt Hunderte Touren
# aus Jahresordnern zurueck, in die er laengst einsortiert hat. Das
# Protokoll bleibt liegen — das Skript kann es weiter zurueckdrehen.
UNDO_DAYS = 14


def logs(max_age_days: Optional[int] = None) -> list:
    """Protokolle, neuestes zuerst — nur Namen. Mit `max_age_days` nur
    solche, deren Umzug hoechstens so lange her ist (Zeit aus dem Namen)."""
    d = log_dir()
    if not d.is_dir():
        return []
    names = sorted((f.name for f in d.iterdir() if _LOG_RE.match(f.name)), reverse=True)
    if max_age_days is None:
        return names
    grenze = datetime.now() - timedelta(days=max_age_days)
    return [n for n in names
            if datetime.strptime(n[len("tours-migrate-"):-len(".jsonl")], "%Y%m%d-%H%M%S") >= grenze]


def log_path(name: str) -> Optional[Path]:
    """Protokoll zu einem Namen — nur aus dem eigenen Ordner."""
    if not _LOG_RE.match(name or ""):
        return None
    p = log_dir() / name
    return p if p.is_file() else None


def _sha1(p: Path) -> str:
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _free_name(dst_dir: Path, name: str, taken: set) -> str:
    stem, suf = name[:-4], name[-4:]
    n = 1
    while (dst_dir / f"{stem}_{n}{suf}").exists() or f"{stem}_{n}{suf}" in taken:
        n += 1
    return f"{stem}_{n}{suf}"


def _recycle_dir(base: Path):
    # Dieselbe Regel wie beim Loeschen im Album (album_files.find_recycle_dir).
    # Hier ohne Import aus routers/, damit das Skript ohne FastAPI laeuft.
    d = base
    for _ in range(2):
        if (d / "#recycle").is_dir():
            return d / "#recycle"
        if d.parent == d:
            break
        d = d.parent
    return None


def _local_date(start_iso):
    if not start_iso:
        return None
    try:
        t = datetime.fromisoformat(start_iso)
    except ValueError:
        return None
    if t.tzinfo is not None:
        t = t.astimezone()          # Zeitzone des Containers (TZ/DSM)
    return t.strftime("%Y-%m-%d")


def make_plan(base: Path) -> dict:
    src_dir = base / tours_index.LEGACY_FOLDER
    plan = {"needed": src_dir.is_dir(), "steps": [], "stay": [], "stubs": [],
            "date_mismatch": [], "errors": []}
    if not src_dir.is_dir():
        return plan

    used = tours_index.usage(base)

    # Inhalte aller GPX in Albumordnern: Dubletten erkennen
    album_hashes = {}
    for d in tours_index._folders(base):
        if d.name == tours_index.LEGACY_FOLDER:
            continue
        if tours_index.folder_kind(d.name, d) not in ("album", "ordner"):
            continue
        for f in d.iterdir():
            if f.is_file() and f.suffix.lower() == ".gpx":
                try:
                    album_hashes.setdefault(_sha1(f), f"{d.name}/{f.name}")
                except OSError as e:
                    plan["errors"].append(f"nicht lesbar: {e.strerror}")

    taken = {}      # Jahr → {Name: Inhalt}, was dieser Plan schon vergeben hat
    for f in sorted(src_dir.iterdir()):
        if not (f.is_file() and f.suffix.lower() == ".gpx"):
            continue
        name = f.name
        m = _DATE_RE.match(name)
        if not m:
            plan["stay"].append({"file": name, "why": "ohne Datum im Namen"})
            continue
        users = used.get((tours_index.LEGACY_FOLDER, name))
        if users:
            plan["stay"].append({"file": name, "why": "von einem Album benutzt",
                                 "albums": [u["album"] for u in users]})
            continue
        try:
            e = tours_index.entry(f, "tours", [])
            h = _sha1(f)
        except OSError as err:
            plan["errors"].append(f"nicht lesbar: {err.strerror}")
            continue
        if e["stub"]:
            plan["stubs"].append({"file": name, "why": e["stub"]})
        ld = _local_date(e["start"])
        if ld and ld != name[:10]:
            plan["date_mismatch"].append({"file": name, "trackpunkt": ld})

        year = m.group(1)
        dst_dir = base / year
        seen = taken.setdefault(year, {})

        if h in album_hashes:
            plan["steps"].append({"op": "recycle", "file": name, "of": album_hashes[h]})
            continue
        twin = next((k for k, v in seen.items() if v == h), None)
        if twin:
            plan["steps"].append({"op": "recycle", "file": name, "of": f"{year}/{twin}"})
            continue
        target = name
        existing = dst_dir / name
        if existing.is_file() or name in seen:
            other_h = seen.get(name) or _sha1(existing)
            if other_h == h:
                plan["steps"].append({"op": "recycle", "file": name, "of": f"{year}/{name}"})
                continue
            target = _free_name(dst_dir, name, set(seen))
        seen[target] = h
        plan["steps"].append({"op": "move", "file": name, "to": f"{year}/{target}"})
    return plan


def summarize(plan: dict) -> dict:
    """Nur Zahlen und Fehlertexte — keine Datei- oder Albumnamen. Das ist
    der Teil, den man ohne Bedenken weitergeben kann."""
    moves = [s for s in plan["steps"] if s["op"] == "move"]
    years = sorted({s["to"][:4] for s in moves})
    return {
        "needed":        plan["needed"],
        "move":          len(moves),
        "renamed":       sum(1 for s in moves if not s["to"].endswith("/" + s["file"])),
        "years":         [years[0], years[-1]] if years else [],
        "year_folders":  len(years),
        "duplicates":    sum(1 for s in plan["steps"] if s["op"] == "recycle"),
        "stay":          len(plan["stay"]),
        "stubs":         len(plan["stubs"]),
        "date_mismatch": len(plan["date_mismatch"]),
        "errors":        list(plan["errors"]),
    }


def run(base: Path, plan: dict) -> dict:
    src_dir = base / tours_index.LEGACY_FOLDER
    recycle = _recycle_dir(base)
    d = log_dir()
    d.mkdir(parents=True, exist_ok=True)
    lp = d / f"tours-migrate-{datetime.now().strftime('%Y%m%d-%H%M%S')}.jsonl"

    res = {"moved": 0, "recycled": 0, "skipped": 0, "problems": [],
           "tours_removed": False, "recycle": recycle is not None, "log": lp.name}
    with open(lp, "w", encoding="utf-8") as log:
        def write(op, frm, to):
            log.write(json.dumps({"op": op, "from": frm, "to": to}, ensure_ascii=False) + "\n")
            log.flush()
            os.fsync(log.fileno())

        write("base", str(base), None)
        for s in plan["steps"]:
            src = src_dir / s["file"]
            if not src.is_file():
                res["skipped"] += 1
                continue
            if s["op"] == "move":
                dst = base / s["to"]
                if dst.exists():                  # seit dem Plan dazugekommen
                    res["problems"].append(f"Ziel belegt, bleibt liegen: {s['file']}")
                    res["skipped"] += 1
                    continue
                if not dst.parent.is_dir():
                    # Neuer Jahresordner: ins Protokoll, damit Rueckgaengig
                    # ihn wieder entfernt (nur, wenn er dann leer ist).
                    dst.parent.mkdir()
                    write("mkdir", s["to"].split("/")[0], None)
                shutil.move(str(src), str(dst))
                write("move", f"{tours_index.LEGACY_FOLDER}/{s['file']}", s["to"])
                res["moved"] += 1
            elif s["op"] == "recycle":
                if recycle is None:
                    res["skipped"] += 1
                    continue
                ziel = recycle / src_dir.relative_to(recycle.parent) / s["file"]
                if ziel.exists():
                    ziel = ziel.with_name(f"{src.stem}_{datetime.now():%Y%m%d_%H%M%S}{src.suffix}")
                ziel.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(ziel))
                write("recycle", f"{tours_index.LEGACY_FOLDER}/{s['file']}", str(ziel))
                res["recycled"] += 1

        try:
            src_dir.rmdir()                       # nur wenn leer
            write("rmdir", tours_index.LEGACY_FOLDER, None)
            res["tours_removed"] = True
        except OSError:
            pass
    return res


def undo(lp: Path) -> dict:
    """Rueckwaerts durch das Protokoll. Ueberschreibt nichts: Liegt am
    alten Platz schon wieder eine Datei, bleibt der Schritt aus."""
    lines = [json.loads(x) for x in lp.read_text(encoding="utf-8").splitlines() if x.strip()]
    if not lines or lines[0].get("op") != "base":
        raise ValueError("Kein Protokoll des Tour-Umzugs")
    base = Path(lines[0]["from"])
    res = {"back": 0, "problems": []}
    for e in reversed(lines[1:]):
        if e["op"] == "rmdir":
            (base / e["from"]).mkdir(exist_ok=True)
            continue
        if e["op"] == "mkdir":
            try:
                (base / e["from"]).rmdir()        # nur wenn leer
            except OSError:
                pass
            continue
        cur = base / e["to"] if e["op"] == "move" else Path(e["to"])
        orig = base / e["from"]
        if orig.exists() or not cur.is_file():
            res["problems"].append(f"nicht zurueck: {e['from']}")
            continue
        orig.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(cur), str(orig))
        res["back"] += 1
    # Das Protokoll ist verbraucht — ein zweites Undo faende nichts mehr,
    # wuerde aber „nicht zurueck" fuer jede Zeile melden.
    lp.rename(lp.with_suffix(".undone"))
    return res
