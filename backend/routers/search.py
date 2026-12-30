"""
routers/search.py
My Photo Diary v2 – MPD Search (session-based)

GET  /api/search?q=...&space=...&limit=...
POST /api/search/rebuild
GET  /api/search/status
GET  /search
"""

import html as _html
import json
import logging
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from config import PHOTO_PATH_SHARED, STATE_DIR
from core.i18n import t as _t
from routers.deps import require_session, available_spaces, require_module

logger = logging.getLogger(__name__)
router = APIRouter()

# MPD_STATE_DIR (SPK): Default ist wie bisher der Backend-Ordner
_INDEX_FILE = STATE_DIR / "mpd_search_index.json"
_build_running = False

_FRONTEND = Path(__file__).parent.parent.parent / "frontend"


# ---------------------------------------------------------------------------
# Umlaut normalization
# ---------------------------------------------------------------------------

def _normalize(text: str) -> str:
    text = text.lower()
    text = text.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    text = text.replace("ß", "ss")
    return text



def _norm_map(text: str):
    """Normalisierter Text plus Abbildung norm-Index -> Original-Index.

    Noetig, weil _normalize die Laenge aendert (ae fuer ä, ss fuer ß). Eine
    im normalisierten Text gefundene Position laesst sich sonst nicht auf den
    Originaltext zurueckrechnen, und der Ausschnitt saesse verschoben."""
    parts, mapping = [], []
    for i, ch in enumerate(text):
        n = _normalize(ch)
        parts.append(n)
        mapping.extend([i] * len(n))
    return "".join(parts), mapping


def _merge_spans(spans: list) -> list:
    """Ueberlappende Trefferbereiche zusammenfassen, damit ein Zeichen nicht
    zweimal in <mark> landet (passiert bei mehreren Suchwoertern)."""
    if not spans:
        return []
    spans = sorted(spans)
    merged = [spans[0]]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _build_snippet(text: str, query_words: list, width: int = 180) -> str:
    """Textausschnitt um den ersten Treffer, Suchwoerter in <mark>.

    Das Frontend setzt den Rueckgabewert per innerHTML ein, deshalb wird hier
    escaped — Albumtexte stammen vom Nutzer und sind ueber Shares auch fuer
    Dritte sichtbar."""
    if not text:
        return ""

    norm, mapping = _norm_map(text)
    spans = []
    for word in query_words:
        if not word:
            continue
        pos = norm.find(word)
        while pos >= 0:
            last = min(pos + len(word) - 1, len(mapping) - 1)
            spans.append((mapping[pos], mapping[last] + 1))
            pos = norm.find(word, pos + len(word))
    spans = _merge_spans(spans)

    if not spans:
        cut = text[:width]
        return _html.escape(cut) + ("…" if len(text) > width else "")

    # Fenster so legen, dass der erste Treffer nicht am Rand klebt
    first = spans[0][0]
    left  = max(0, first - width // 3)
    right = min(len(text), left + width)

    out, pos = [], left
    for start, end in spans:
        if end <= left or start >= right:
            continue
        start, end = max(start, left), min(end, right)
        if start > pos:
            out.append(_html.escape(text[pos:start]))
        out.append("<mark>" + _html.escape(text[start:end]) + "</mark>")
        pos = end
    out.append(_html.escape(text[pos:right]))

    return ("…" if left > 0 else "") + "".join(out) + ("…" if right < len(text) else "")


# ---------------------------------------------------------------------------
# Build index
# ---------------------------------------------------------------------------

def _find_context_photos(elements: list, fallback: str) -> dict:
    """
    Assigns each text element the closest photo before or after it.
    For the search-result preview: text together with a relevant photo.
    """
    photo_files = {}
    last_photo = fallback

    for elem in elements:
        if elem.get("type") in ("photo", "video") and "file" in elem:
            last_photo = elem["file"]
        elif elem.get("type") == "text":
            photo_files[elem.get("id", "")] = last_photo

    return photo_files


def _build_index_sync(personal_path=None, personal_owner=None):
    """Build the search index synchronously (for background task)."""
    global _build_running
    _build_running = True

    try:
        spaces = {}
        if PHOTO_PATH_SHARED and Path(PHOTO_PATH_SHARED).exists():
            spaces["shared"] = Path(PHOTO_PATH_SHARED)
        if personal_path and personal_path.exists():
            spaces["personal"] = personal_path

        index = {"built": datetime.now().isoformat(), "entries": []}

        for space, base in spaces.items():
            for album_dir in sorted(base.iterdir()):
                if not album_dir.is_dir():
                    continue
                album_json = album_dir / "album.json"
                if not album_json.exists():
                    continue

                try:
                    with open(album_json, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    continue

                meta     = data.get("meta", {})
                elements = data.get("elements", [])
                title    = meta.get("title", album_dir.name)
                year     = meta.get("year", 0)
                thumb    = meta.get("thumbnail", "")

                context_photos = _find_context_photos(elements, thumb)
                # BlurHash des Vorschaubilds je Treffer (additiv 30.12.2026)
                bh_of = {e.get("file"): e.get("blurhash") for e in elements
                         if e.get("type") == "photo" and e.get("blurhash")}

                # Album entry
                album_text = " ".join(filter(None, [
                    title,
                    meta.get("description", ""),
                    str(year),
                ]))
                index["entries"].append({
                    "type":      "album",
                    "space":     space,
                    "album":     album_dir.name,
                    "album_title": title,
                    "year":      year,
                    "text":      album_text,
                    "text_norm": _normalize(album_text),
                    "thumbnail": thumb,
                    "context_photo": thumb,
                    "blurhash": bh_of.get(thumb),
                })

                # Link elements (PDX v1.4.1): Titel und Notiz sind vom
                # Nutzer getippter Text — ohne sie waere ein benannter Link
                # das einzige beschriftete Element, das die Suche nicht findet.
                for elem in elements:
                    if elem.get("type") != "link":
                        continue
                    link_text = " ".join(filter(None, [
                        elem.get("title", ""),
                        elem.get("note", ""),
                    ])).strip()
                    if not link_text:
                        continue
                    photo = context_photos.get(elem.get("id", ""), thumb)
                    index["entries"].append({
                        "type":      "link",
                        "space":     space,
                        "album":     album_dir.name,
                        "album_title": title,
                        "year":      year,
                        "text":      link_text,
                        "text_norm": _normalize(link_text),
                        "thumbnail": photo,
                        "context_photo": photo,
                        "blurhash": bh_of.get(photo),
                        "element_id": elem.get("id", ""),
                    })

                # Text elements
                for elem in elements:
                    if elem.get("type") == "text" and elem.get("text"):
                        elem_text = elem["text"]
                        photo = context_photos.get(elem.get("id", ""), thumb)
                        index["entries"].append({
                            "type":      "text",
                            "space":     space,
                            "album":     album_dir.name,
                            "album_title": title,
                            "year":      year,
                            "text":      elem_text,
                            "text_norm": _normalize(elem_text),
                            "thumbnail": photo,
                            # Das Frontend erwartet diese drei: Sprungmarke,
                            # Vorschaubild je Treffer und Stil-Pille.
                            "context_photo": photo,
                            "blurhash": bh_of.get(photo),
                            "element_id": elem.get("id", ""),
                            "style": elem.get("style", ""),
                        })

        # Sicherheits-Audit 02.09.2026 (H3): Der Index ist global, enthält
        # aber den Personal-Space des auslösenden Nutzers — Personal-Einträge
        # tragen deshalb den Eigentümer, search() filtert darauf. format=2
        # erzwingt den Neubau alter Indizes ohne owner-Feld, format=3 den
        # der Indizes ohne blurhash (30.12.2026).
        index["format"] = 3
        for e in index["entries"]:
            if e["space"] == "personal":
                e["owner"] = personal_owner

        with open(_INDEX_FILE, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False)

        logger.info("Search index built: %d entries", len(index["entries"]))

    except Exception as e:
        logger.error("Index build error: %s", e, exc_info=True)
    finally:
        _build_running = False


def invalidate_search_index():
    """Deletes the index; rebuilt on the next search call."""
    if _INDEX_FILE.exists():
        _INDEX_FILE.unlink()
        logger.info("Search index invalidated")


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _score_entry(entry: dict, query_words: list, query_norm: str) -> float:
    text_norm = entry.get("text_norm", "")
    if not text_norm:
        return 0.0

    score = 0.0
    for word in query_words:
        word_score = 0.0
        if word in text_norm:
            word_score = 1.0
            if text_norm.startswith(word) or (" " + word) in text_norm:
                word_score += 0.5
        if word_score == 0:
            return 0.0
        score += word_score

    # Bonus for exact phrase
    if query_norm in text_norm:
        score += 2.0

    # Bonus for album-title hits (only when word_score > 0)
    if entry.get("type") == "album" and score > 0:
        score += 1.0

    return score


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/api/search")
async def search(
    request: Request,
    background_tasks: BackgroundTasks,
    q:     str = Query(..., min_length=2),
    space: str = Query("all", pattern="^(shared|personal|all)$"),
    limit: int = Query(50, ge=1, le=200),
):
    session = require_session(request)
    require_module(session, "search", request)

    if not _INDEX_FILE.exists():
        if not _build_running:
            background_tasks.add_task(_build_index_sync, session.personal_path, session.user)
        return JSONResponse(
            {"detail": "Suchindex wird erstellt, bitte kurz warten..."},
            status_code=202,
        )

    try:
        with open(_INDEX_FILE, "r", encoding="utf-8") as f:
            index = json.load(f)
    except Exception as e:
        raise HTTPException(500, _t("search.index_error", request, {"msg": str(e)}))

    # Alt-Index ohne owner-Felder (H3): verwerfen und neu bauen lassen.
    if index.get("format") != 3:
        invalidate_search_index()
        if not _build_running:
            background_tasks.add_task(_build_index_sync, session.personal_path, session.user)
        return JSONResponse(
            {"detail": "Suchindex wird erstellt, bitte kurz warten..."},
            status_code=202,
        )

    query_norm  = _normalize(q)
    query_words = query_norm.split()
    allowed     = available_spaces(session)

    results = []
    for entry in index.get("entries", []):
        if space != "all" and entry["space"] != space:
            continue
        if entry["space"] not in allowed:
            continue
        # H3: Personal-Einträge gehören genau ihrem Eigentümer — der Index
        # ist global und enthält den Personal-Space des letzten Erbauers.
        if entry["space"] == "personal" and entry.get("owner") != session.user:
            continue

        score = _score_entry(entry, query_words, query_norm)
        if score > 0:
            # snippet haengt am Suchbegriff und gehoert deshalb nicht in den
            # Index, sondern wird je Anfrage gebaut.
            results.append({
                **entry,
                "score": score,
                "snippet": _build_snippet(entry.get("text", ""), query_words),
            })

    results.sort(key=lambda x: (-x["score"], -x.get("year", 0)))
    results = results[:limit]

    return {
        "query":   q,
        "results": results,
        "count":   len(results),
        "total":   len(index.get("entries", [])),
    }


@router.post("/api/search/rebuild")
async def rebuild_search_index(request: Request, background_tasks: BackgroundTasks):
    session = require_session(request)
    require_module(session, "search", request)
    if _build_running:
        return {"status": "already_running"}
    invalidate_search_index()
    background_tasks.add_task(_build_index_sync, session.personal_path, session.user)
    return {"status": "started"}


@router.get("/api/search/status")
async def search_index_status(request: Request):
    session = require_session(request)
    require_module(session, "search", request)
    if _build_running:
        return {"status": "building"}
    if _INDEX_FILE.exists():
        try:
            with open(_INDEX_FILE, "r", encoding="utf-8") as f:
                index = json.load(f)
            return {
                "status": "ready",
                "entries": len(index.get("entries", [])),
                "built": index.get("built", "?"),
            }
        except Exception:
            return {"status": "error"}
    return {"status": "not_built"}


@router.get("/search")
async def search_page(request: Request):
    path = _FRONTEND / "search.html"
    if not path.exists():
        raise HTTPException(404, _t("search.frontend_not_found", request))
    return FileResponse(path)


# ── Ereignisse aus dem Kern (core/events, 09.09.2026) ────────────────────
# Der Kern importiert dieses Modul nicht mehr; er meldet nur „Album
# geaendert", und der Index wird hier entwertet. Fehlt das Suchmodul in
# einer Installation, fehlt einfach der Handler.
from core import events as _events  # noqa: E402


def _on_album_changed(**_):
    invalidate_search_index()


_events.subscribe("album_changed", _on_album_changed)
_events.subscribe("photo_meta_changed", _on_album_changed)
