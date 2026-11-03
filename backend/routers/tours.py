"""
routers/tours.py
My Photo Diary v2 – MPD Tours (session-based)

GET    /api/tours                          alle Touren im Familienbestand
GET    /api/tours/file/{folder}/{filename} eine GPX ausliefern
POST   /api/tours/place                    Tour in ein Album legen
DELETE /api/tours/file/{folder}/{filename} Tour in den Papierkorb
GET    /api/tours/migrate                  Umzug aus tours/: Probelauf (Admin)
GET    /api/tours/migrate/logs             Protokolle, neuestes zuerst (Admin)
POST   /api/tours/migrate/run              Umzug ausfuehren (Admin)
POST   /api/tours/migrate/undo             letzten Umzug zurueckdrehen (Admin)
GET    /api/tours/{filename}               alt: GPX nur per Name (App)
POST   /api/tours/copy                     alt: wie place, fuer aeltere App-Staende

Seit 29.09.2026 (privat/docs/specs/TOURS.md): Touren liegen nicht mehr alle in
`shared/tours/`, sondern offen im Durchlauf-Ordner des Jahres und
eingefuegt im Albumordner. Die Liste kommt aus `core/tours_index.py`.

Nur der Familienbestand (`shared`) — Touren liegen in der
Ursprungsinstallation nur dort.
"""

import asyncio
import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

import config
from core import events
from core import tours_index
from core import tours_migrate
from core.i18n import t as _t
from routers.deps import require_session, get_path, is_readonly, require_module

logger = logging.getLogger(__name__)
router = APIRouter()


def _base() -> Path:
    # Zur Laufzeit lesen, nicht beim Import binden — die Tests biegen
    # config.PHOTO_PATH_SHARED um.
    return Path(config.PHOTO_PATH_SHARED)


class PlaceTourRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder:   str = Field(min_length=1)
    filename: str = Field(min_length=1)
    album:    str = Field(min_length=1)
    space:    str = "shared"
    # True: der Server haengt das Tour-Element selbst an die album.json
    # (Einfuegen von /tours aus). False: der Album-Editor fuegt es ein und
    # speichert selbst — so wie bisher nach /copy.
    append:   bool = False


class CopyTourRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1)
    album:    str = Field(min_length=1)
    space:    str = "shared"


def _guard(request: Request):
    session = require_session(request)
    require_module(session, "tours", request)
    if session.is_demo:
        raise HTTPException(403, _t("tours.demo_unavailable", request))
    return session


def _safe_name(name: str) -> bool:
    return (bool(name) and "/" not in name and "\\" not in name
            and ".." not in name and not name.startswith("."))


def _tour_path(request: Request, folder: str, filename: str) -> Path:
    """Pfad einer Tour im Familienbestand — mit derselben Haertung wie
    `resolve_media_path` (resolve + is_relative_to, faengt Symlinks)."""
    if not _safe_name(folder) or not _safe_name(filename):
        raise HTTPException(400, _t("tours.invalid_path", request))
    if not filename.lower().endswith(".gpx"):
        raise HTTPException(400, _t("tours.invalid_filename", request))
    base = _base().resolve()
    path = (base / folder / filename).resolve()
    if not path.is_relative_to(base):
        raise HTTPException(400, _t("tours.invalid_path", request))
    if not path.is_file():
        raise HTTPException(404, _t("tours.gpx_not_found", request, {"filename": filename}))
    return path


# ---------------------------------------------------------------------------
# Lesen
# ---------------------------------------------------------------------------

@router.get("/api/tours")
async def list_tours(request: Request):
    _guard(request)
    base = _base()
    if not base.is_dir():
        return {"tours": [], "count": 0}
    # Beim ersten Aufruf nach dem Start wird jede GPX geparst — das darf
    # den Event-Loop nicht blockieren.
    tours = await asyncio.to_thread(tours_index.list_tours, base)
    return {"tours": tours, "count": len(tours)}


@router.get("/api/tours/file/{folder}/{filename}")
async def get_tour_file(request: Request, folder: str, filename: str):
    _guard(request)
    path = _tour_path(request, folder, filename)
    return FileResponse(path, media_type="application/gpx+xml",
                        headers={"Cache-Control": "private, max-age=3600"})


# ---------------------------------------------------------------------------
# Einfuegen
# ---------------------------------------------------------------------------

def _append_tour_element(album_json: Path, filename: str,
                         source_album: Optional[str], request: Request) -> dict:
    """Tour-Element ans Album-Ende — Backup + atomares Schreiben wie beim
    Einsortieren von Fotos (`album_files._append_media_element`)."""
    from routers.albums import create_backup, _write_atomic, invalidate_albums_cache
    try:
        data = json.loads(album_json.read_text(encoding="utf-8"))
        ids = [int(e["id"]) for e in data.get("elements", [])
               if e.get("id") and str(e["id"]).isdigit()]
        elem = {"id": str(max(ids, default=0) + 1).zfill(4),
                "type": "tour", "file": filename}
        if source_album:
            elem["source_album"] = source_album
        data.setdefault("elements", []).append(elem)
        data.setdefault("meta", {})["modified"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        create_backup(album_json)
        _write_atomic(album_json, data)
        invalidate_albums_cache()
        events.emit("album_changed")
        return elem
    except Exception as e:
        logger.error("Tour-Element anhaengen fehlgeschlagen (%s): %s", album_json.parent.name, e)
        raise HTTPException(500, _t("album.entry_failed", request))


def _place(request: Request, session, folder: str, filename: str,
           album: str, space: str, append: bool) -> dict:
    """Tour in ein Album legen (TOURS.md §4.2, §4.3).

    * Liegt sie offen (Durchlauf, alter Sammelordner, loser Ordner) und das
      Ziel ist im Familienbestand → VERSCHIEBEN. Danach gibt es sie einmal.
    * Liegt sie schon in einem Albumordner → nicht bewegen, das Element
      zeigt per `source_album` dorthin. Eine Kopie waere die Doppelung,
      die der Umbau abschaffen soll.
    * Ziel im persoenlichen Bereich → kopieren wie bisher; `source_album`
      reicht nicht ueber Bereiche hinweg, und aus dem Familienbestand wird
      nichts herausgenommen.

    Kollision im Ziel: bytegleich = dieselbe Tour, die vorhandene wird
    benutzt; anderer Inhalt = `_1` (Regel wie beim Einsortieren).
    """
    from routers.album_files import _resolve_collision, _discard

    src = _tour_path(request, folder, filename)
    if not _safe_name(album):
        raise HTTPException(400, _t("tours.invalid_path", request))
    if is_readonly(session, space):
        raise HTTPException(403, _t("album.space_readonly", request,
                                    {"space": space, "role": session.role}))
    base = get_path(session, space, request).resolve()
    dest_dir = (base / album).resolve()
    if not dest_dir.is_relative_to(base) or not dest_dir.is_dir():
        raise HTTPException(404, _t("tours.album_folder_not_found", request, {"album": album}))
    if append and not (dest_dir / "album.json").is_file():
        raise HTTPException(404, _t("tours.album_folder_not_found", request, {"album": album}))

    same_space = space == "shared"
    kind = tours_index.folder_kind(folder, src.parent)
    source_album = None
    action = "none"

    if src.parent == dest_dir:
        final = filename                                   # liegt schon dort
    elif same_space and kind == "album":
        final, source_album, action = filename, folder, "reference"
    else:
        status, final = _resolve_collision(src, dest_dir, filename)
        if status == "duplicate":
            # Dieselbe Tour liegt schon im Ziel: die vorhandene benutzen.
            # Die offene Kopie ist dann eine Dublette und geht in den
            # Papierkorb — sonst stuende sie weiter als „offen" in der Liste.
            if same_space:
                _discard(src, base, src.parent)
            action = "duplicate"
        elif same_space:
            shutil.move(str(src), str(dest_dir / final))
            action = "moved"
        else:
            shutil.copy2(src, dest_dir / final)
            action = "copied"

    elem = None
    if append:
        elem = _append_tour_element(dest_dir / "album.json", final, source_album, request)

    logger.info("Tour %s/%s → %s (%s): %s%s", folder, filename, album, space, action,
                f" als {final}" if final != filename else "")
    # N2: nur Namen, kein NAS-Pfad
    return {"ok": True, "file": final, "source_album": source_album,
            "action": action, "element": elem}


@router.post("/api/tours/place")
async def place_tour(request: Request, body: PlaceTourRequest):
    session = _guard(request)
    return _place(request, session, body.folder, body.filename,
                  body.album, body.space, body.append)


@router.post("/api/tours/copy")
async def copy_tour(request: Request, body: CopyTourRequest):
    """Alt, fuer aeltere App-Staende: kennt nur den Dateinamen. Gesucht wird
    im alten Sammelordner, sonst die offene Tour gleichen Namens.

    Frueher 409, wenn die Datei im Album schon lag — die Aufrufer werten
    409 als „schon da, weiter". Das bleibt so."""
    session = _guard(request)
    if not _safe_name(body.filename) or not _safe_name(body.album):
        raise HTTPException(400, _t("tours.invalid_path", request))
    dest = _base() / body.album / body.filename
    if body.space == "shared" and dest.is_file():
        raise HTTPException(409, _t("tours.already_in_album", request,
                                    {"filename": body.filename, "album": body.album}))
    folder = None
    if (_base() / tours_index.LEGACY_FOLDER / body.filename).is_file():
        folder = tours_index.LEGACY_FOLDER
    else:
        for t in await asyncio.to_thread(tours_index.list_tours, _base()):
            if t["filename"] == body.filename and t["kind"] in ("durchlauf", "ordner"):
                folder = t["folder"]
                break
    if folder is None:
        raise HTTPException(404, _t("tours.gpx_not_found", request, {"filename": body.filename}))
    res = _place(request, session, folder, body.filename, body.album, body.space, False)
    return {"ok": True, "dest": res["file"]}


# ---------------------------------------------------------------------------
# Loeschen
# ---------------------------------------------------------------------------

@router.delete("/api/tours/file/{folder}/{filename}")
async def delete_tour(request: Request, folder: str, filename: str):
    """Tour in den Papierkorb der Freigabe (TOURS.md §4.2).

    Gesperrt (409), solange ein Album sie benutzt — auch ueber
    `source_album` aus einem anderen Album. Sonst zeigte dort ein Element
    ins Leere. Loeschen ist Kuratoren-Sache wie jedes Aufraeumen im
    Familienbestand.
    """
    from routers.album_files import find_recycle_dir, recycle_target_dir

    session = _guard(request)
    if is_readonly(session, "shared"):
        raise HTTPException(403, _t("album.space_readonly", request,
                                    {"space": "shared", "role": session.role}))
    path = _tour_path(request, folder, filename)
    base = _base().resolve()

    used = (await asyncio.to_thread(tours_index.usage, base)).get((folder, filename), [])
    if used:
        raise HTTPException(409, _t("tours.in_use", request,
                                    {"albums": ", ".join(u["album"] for u in used)}))

    recycle = find_recycle_dir(base)
    if recycle is None:
        path.unlink()
        logger.info("Tour %s/%s geloescht (kein Papierkorb)", folder, filename)
        return {"ok": True, "recycled": False}
    ziel_dir = recycle_target_dir(recycle, path.parent)
    ziel_dir.mkdir(parents=True, exist_ok=True)
    ziel = ziel_dir / filename
    if ziel.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        ziel = ziel_dir / f"{path.stem}_{stamp}{path.suffix}"
    shutil.move(str(path), str(ziel))
    logger.info("Tour %s/%s in den Papierkorb", folder, filename)
    return {"ok": True, "recycled": True}


# ---------------------------------------------------------------------------
# Umzug aus tours/ (TOURS.md §5) — Knoepfe statt Terminal, weil MPD auf der
# NAS als Paket laeuft. Derselbe Code wie scripts/tours_migrate.py.
# ---------------------------------------------------------------------------

class UndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    log: str = Field(min_length=1)


def _admin(request: Request):
    session = _guard(request)
    if is_readonly(session, "shared"):
        raise HTTPException(403, _t("album.space_readonly", request,
                                    {"space": "shared", "role": session.role}))
    return session


@router.get("/api/tours/migrate")
async def migrate_plan(request: Request):
    """Probelauf. Aendert nichts. `summary` hat nur Zahlen, `plan` die Namen."""
    _admin(request)
    plan = await asyncio.to_thread(tours_migrate.make_plan, _base())
    return {"summary": tours_migrate.summarize(plan), "plan": plan,
            "logs": tours_migrate.logs(tours_migrate.UNDO_DAYS)}


@router.get("/api/tours/migrate/logs")
async def migrate_logs(request: Request):
    """Nur die Protokollnamen — billig, fuer den Rueckgaengig-Knopf, auch
    wenn tours/ nach dem Umzug nicht mehr existiert. Nur Umzuege der
    letzten UNDO_DAYS Tage: danach blendet /tours die Leiste aus."""
    _admin(request)
    return {"logs": tours_migrate.logs(tours_migrate.UNDO_DAYS),
            "undo_days": tours_migrate.UNDO_DAYS}


@router.post("/api/tours/migrate/run")
async def migrate_run(request: Request):
    _admin(request)
    base = _base()
    plan = await asyncio.to_thread(tours_migrate.make_plan, base)
    if not plan["needed"]:
        return {"ok": True, "moved": 0, "nothing": True}
    # Die Werkbank haengt den echten Bestand nur lesend ein — dort darf der
    # Probelauf laufen, der Umzug nicht. Ohne diese Pruefung scheiterte er
    # mitten im ersten shutil.move.
    if not (os.access(base, os.W_OK) and os.access(base / tours_index.LEGACY_FOLDER, os.W_OK)):
        raise HTTPException(409, _t("tours.store_readonly", request))
    res = await asyncio.to_thread(tours_migrate.run, base, plan)
    logger.info("Tour-Umzug: %d verschoben, %d Papierkorb, %d uebersprungen, Protokoll %s",
                res["moved"], res["recycled"], res["skipped"], res["log"])
    return {"ok": True, **res}


@router.post("/api/tours/migrate/undo")
async def migrate_undo(request: Request, body: UndoRequest):
    _admin(request)
    lp = tours_migrate.log_path(body.log)
    # Nach UNDO_DAYS nur noch per Skript — der Knopf ist dann weg, und ein
    # alter Aufruf soll nicht still Hunderte Touren zurueckholen.
    if lp is None or body.log not in tours_migrate.logs(tours_migrate.UNDO_DAYS):
        raise HTTPException(404, _t("tours.invalid_path", request))
    try:
        res = await asyncio.to_thread(tours_migrate.undo, lp)
    except ValueError:
        raise HTTPException(400, _t("tours.invalid_path", request))
    logger.info("Tour-Umzug %s zurueckgedreht: %d zurueck, %d nicht moeglich",
                body.log, res["back"], len(res["problems"]))
    return {"ok": True, **res}


# Muss nach allen festen /api/tours/<wort>-Routen stehen — sonst faengt
# {filename} auch „migrate".
@router.get("/api/tours/{filename}")
async def get_tour(request: Request, filename: str):
    """Alt: GPX nur ueber den Dateinamen. Die App laedt die Karte so
    (Stand 29.09.2026) — nach dem Umzug liegt aber nichts mehr in tours/.
    Deshalb: erst tours/, sonst die Tour gleichen Namens, wo immer sie
    liegt; offene vor eingefuegten. Neue Aufrufer nehmen
    /api/tours/file/{folder}/{filename}, der Name ist nicht eindeutig."""
    _guard(request)
    if not _safe_name(filename) or not filename.lower().endswith(".gpx"):
        raise HTTPException(400, _t("tours.invalid_filename", request))
    folder = tours_index.LEGACY_FOLDER
    if not (_base() / folder / filename).is_file():
        rank = {"durchlauf": 0, "ordner": 1, "album": 2}
        hits = [t for t in await asyncio.to_thread(tours_index.list_tours, _base())
                if t["filename"] == filename]
        if not hits:
            raise HTTPException(404, _t("tours.gpx_not_found", request, {"filename": filename}))
        folder = min(hits, key=lambda t: rank.get(t["kind"], 9))["folder"]
    path = _tour_path(request, folder, filename)
    return FileResponse(path, media_type="application/gpx+xml",
                        headers={"Cache-Control": "private, max-age=3600"})
