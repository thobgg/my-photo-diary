"""
routers/timeline.py
My Photo Diary v2 — GET /api/timeline: chronologische Medienansicht
(native App, additiv 09/2026). Vertrag: privat/docs/API_CHANGES.md.

Grundpaket (Entscheidung 03.09.2026): Der Zeitstrahl ist die
Grund-Blätteransicht — KEIN Modul-Gating (das kurzlebige Modul
'timeline' vom 01.09. wurde wieder ausgebaut).
"""

import asyncio
import base64
import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response

from core import timeline_index
from core.media_types import is_editable
from routers.deps import (
    available_spaces, get_path, media_urls, require_session,
)
from routers.media import _etag_matches

logger = logging.getLogger(__name__)
router = APIRouter()


def _key(item: dict, space: str) -> tuple:
    return (item["dt"], space, item["album"], item["file"])


def _encode_cursor(key: tuple) -> str:
    raw = json.dumps(list(key), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> tuple:
    try:
        parts = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        assert isinstance(parts, list) and len(parts) == 4
        return tuple(str(p) for p in parts)
    except Exception:
        raise HTTPException(400, "cursor ungueltig")


# Zusammengefuehrte, sortierte Liste je Indexstand. Die Sortierung haengt
# nur vom Index ab, nicht vom Abruf — sie je Seite neu zu rechnen hiess
# bei 42 Seiten 42-mal 20.000 Eintraege sortieren. Gemerkt werden die
# letzten Staende; die Index-Listen selbst sind der Schluessel (Vergleich
# per Identitaet), ein neuer Bau ergibt eine neue Liste und damit einen
# neuen Eintrag.
_MERGED: list = []   # [(per_space, rows, standmarken)], neueste zuerst
_MERGED_KEEP = 4
_STAND_KEEP = 32     # Standmarken je Indexstand (eine je Filterkombination)
_merged_lock = threading.Lock()


def _merged(per_space: list) -> tuple:
    """(Zeilen, Standmarken). Zeilen sind (key, item, space), absteigend
    nach Aufnahmezeitpunkt; space/album/file als stabile Tie-Breaker
    (identisch zum Cursor). Die Standmarken gehoeren zu genau diesem
    Indexstand, siehe _stand()."""
    with _merged_lock:
        for known, rows, stands in _MERGED:
            if len(known) == len(per_space) and all(
                    a[0] == b[0] and a[1] is b[1] for a, b in zip(known, per_space)):
                return rows, stands
    rows = [(_key(it, sp), it, sp) for sp, items in per_space for it in items]
    rows.sort(key=lambda r: r[0], reverse=True)
    stands: dict = {}
    with _merged_lock:
        _MERGED.insert(0, (list(per_space), rows, stands))
        del _MERGED[_MERGED_KEEP:]
    return rows, stands


def _merged_rows(per_space: list) -> list:
    return _merged(per_space)[0]


def _filtered(rows: list, album, referenced, kinds, date) -> list:
    if album is not None:
        rows = [r for r in rows if r[1].get("album") == album]
    if referenced is not None:
        rows = [r for r in rows if bool(r[1].get("referenced")) == referenced]
    if kinds is not None:
        rows = [r for r in rows if r[1].get("folder", "folder") in kinds]
    if date:
        # item["dt"] ist "YYYY-MM-DDTHH:MM:SS" — Präfixvergleich reicht.
        rows = [r for r in rows if (r[1].get("dt") or "").startswith(date)]
    return rows


def _server_version() -> str:
    try:
        from main import VERSION
        return VERSION
    except Exception:
        return ""


def _stand_of(rows: list) -> str:
    """Pruefsumme ueber alles, was die Antwort je Eintrag bestimmt. Die
    Server-Version geht mit ein: Nach einem Update gilt jeder gemerkte
    Stand als veraltet, falls sich am Aufbau der Antwort (Bildadressen)
    etwas geaendert hat."""
    h = hashlib.sha1(_server_version().encode("utf-8"))
    for key, it, _sp in rows:
        h.update(repr((key, it.get("v"), it.get("date_source"), it.get("type"),
                       it.get("referenced"), it.get("locked"), it.get("folder"),
                       it.get("resolution"), it.get("blurhash"))
                      ).encode("utf-8", "backslashreplace"))
    return h.hexdigest()[:20]


def _stand(per_space: list, album, referenced, kinds, date) -> str:
    """Standmarke (additiv 01/2027): eine Marke ueber den GANZEN Zeitstrahl
    dieser Abfrage — nach den Filtern, vor Cursor und limit. Gleiche Marke
    heisst: keine Seite dieser Abfrage hat sich geaendert. Ein Client, der
    den Zeitstrahl behalten hat, fragt damit mit EINEM Abruf, ob er noch
    stimmt (If-None-Match auf der ersten Seite → 304).

    Kein Zaehler, kein Protokoll: Die Marke entsteht aus dem Index, und
    der entsteht aus Ordnern und album.json. Gerechnet wird sie einmal je
    Indexstand und Filter; die 42 Seiten eines Durchgangs teilen sie sich.
    Laeuft im Thread."""
    rows, stands = _merged(per_space)
    fkey = (album, referenced, None if kinds is None else tuple(sorted(kinds)), date)
    with _merged_lock:
        known = stands.get(fkey)
    if known is not None:
        return known
    stand = _stand_of(_filtered(rows, album, referenced, kinds, date))
    with _merged_lock:
        if len(stands) >= _STAND_KEEP:
            stands.clear()
        stands[fkey] = stand
    return stand


def _select_page(per_space: list, album, referenced, kinds, date, ckey, limit: int):
    """Eine Seite des Zeitstrahls: (Eintraege, total, gibt-es-mehr,
    Schluessel des letzten Eintrags). Laeuft im Thread."""
    rows = _filtered(_merged_rows(per_space), album, referenced, kinds, date)

    total = len(rows)   # nach den Filtern, vor dem Cursor — fuer Zaehler
    if ckey is not None:
        rows = [r for r in rows if r[0] < ckey]

    page = rows[:limit]

    out = []
    for _k, item, space in page:
        # URL-Schema zentral in deps.media_urls() — identisch zur Album-Antwort
        thumbnails, original = media_urls(space, item["album"], item["file"],
                                          version=item.get("v"))
        entry = {
            "date"       : item["dt"],
            "date_source": item["date_source"],
            "space"      : space,
            "album"      : item["album"],
            "folder"     : item.get("folder", "album"),
            "file"       : item["file"],
            "type"       : item["type"],
            "referenced" : item["referenced"],
            "locked"     : item["locked"],
            "thumbnails" : thumbnails,
            "original"   : original,
            # Format-Haelfte der Bearbeitbarkeit, wie in der
            # Album-Antwort. Die Rechte-Haelfte kennt der Client aus
            # `rights` (/api/whoami).
            "editable_format": is_editable(item["file"]),
        }
        if item.get("resolution"):
            entry["resolution"] = item["resolution"]
        if item.get("blurhash"):
            entry["blurhash"] = item["blurhash"]
        out.append(entry)

    return out, total, len(rows) > limit, (page[-1][0] if page else None)


@router.get("/api/timeline")
async def get_timeline(
    request: Request,
    response: Response,
    cursor : Optional[str] = None,
    limit  : int = Query(200, ge=1, le=500),
    date   : Optional[str] = Query(None, description="nur dieser Aufnahmetag, YYYY-MM-DD"),
    space  : Optional[str] = Query(None, description="nur dieser Bestand: shared | personal"),
    album  : Optional[str] = Query(None, description="nur dieser Ordner (Album oder Durchlauf)"),
    referenced: Optional[bool] = Query(None, description="true = nur kuratierte, false = nur unzugeordnete Dateien"),
    folder : Optional[str] = Query(None, description="Ordnerarten, kommagetrennt: album, durchlauf, folder"),
):
    """`date` (additiv 05.09.2026): filtert auf einen Aufnahmetag. Ohne
    ihn müsste ein Client für „die Fotos dieses Tages" durch alle Seiten
    blättern oder sich einen Cursor bauen — dessen Aufbau ist bewusst
    undokumentiert, damit wir ihn ändern können."""
    session = require_session(request)
    if date is not None and (len(date) != 10 or date[4] != "-" or date[7] != "-"):
        raise HTTPException(400, "date als YYYY-MM-DD angeben")
    # space/album/referenced (additiv 08.09.2026) tragen die Durchlauf-
    # Ansicht im Web: „alles Unzugeordnete in diesem Bestand". Ein Bestand,
    # den das Konto nicht sieht, ist kein 403, sondern schlicht leer —
    # available_spaces() entscheidet, wie ueberall.
    spaces = available_spaces(session)
    if space is not None:
        if space not in ("shared", "personal"):
            raise HTTPException(400, "space: shared oder personal")
        spaces = [s for s in spaces if s == space]

    per_space: list = []  # (sp, items)
    for sp in spaces:
        base = Path(get_path(session, sp))
        if not await asyncio.to_thread(base.is_dir):
            continue
        per_space.append((sp, await timeline_index.get_index_async(base)))

    if folder is not None:
        kinds = {k.strip() for k in folder.split(",") if k.strip()}
        if not kinds or not kinds <= {"album", "durchlauf", "folder"}:
            raise HTTPException(400, "folder: album, durchlauf, folder")
    else:
        kinds = None
    ckey = _decode_cursor(cursor) if cursor else None

    # Standmarke und ETag (additiv 01/2027). Der ETag haengt an der Marke
    # ueber den ganzen Zeitstrahl, nicht nur an dieser Seite: Er aendert
    # sich also auch, wenn eine ANDERE Seite sich aendert. Das ist
    # zulaessig (ein Validator darf zu oft wechseln, nie zu selten) und
    # gewollt — ein 304 auf die erste Seite sagt dem Client, dass der
    # ganze Zeitstrahl noch stimmt. Schwach (W/), weil dieselbe Antwort
    # mit und ohne gzip ausgeliefert wird.
    stand = await asyncio.to_thread(_stand, per_space, album, referenced, kinds, date)
    seite = hashlib.sha1(f"{cursor or ''}|{limit}".encode("utf-8")).hexdigest()[:8]
    etag = f'"{stand}-{seite}"'
    cache_headers = {"ETag": "W/" + etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=cache_headers)
    response.headers.update(cache_headers)

    # Filtern und Ausschneiden im Thread: bei 20.000 Eintraegen sind das
    # je Seite einige zehntausend Vergleiche, in denen die Hauptschleife
    # sonst keinen Bildabruf beantwortet — und die App holt 42 Seiten.
    out, total, more, last_key = await asyncio.to_thread(
        _select_page, per_space, album, referenced, kinds, date, ckey, limit)

    return {
        "items"      : out,
        "count"      : len(out),
        "total"      : total,
        "next_cursor": _encode_cursor(last_key) if more else None,
        "stand"      : stand,
    }
