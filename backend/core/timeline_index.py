"""
core/timeline_index.py
My Photo Diary v2 — chronologischer Medien-Index für /api/timeline
(native App, additiv 09/2026).

Google-Photos-artige Zeitleiste über alle Medien eines Space — auch
Dateien, die in keinem album.json referenziert sind (referenced=false):
das ist der Kern der Ansicht und macht sie fürs kommende Kamera/Upload-
Feature wertvoll.

Inhalt je Bestand (= Basis-Pfad):
  1. Referenzen aus allen album.json (inkl. source_album-Auflösung):
     liefern referenced/locked/resolution je (Ordner, Datei).
  2. Alle Mediendateien der Album-Ordner mit Aufnahmezeitpunkt:
     Dateiname (YYYY-MM-DD_HH-MM-SS…, einzige Quelle mit Uhrzeit;
     bevorzugt wie überall in core/exif.py) → EXIF-Datum aus dem
     persistenten Cache (get_photo_meta_cached, Tagesgenauigkeit)
     → Datei-mtime. Quelle steht in date_source.

Seit 01/2027 wird der Index nicht mehr bei jeder Änderung neu gebaut,
sondern ABGEGLICHEN (Muster: PhotoPrism und die Bibliotheken von Immich —
je Datei gemerkte Änderungszeit und Größe, neu gelesen wird nur, was sich
geändert hat). Bis dahin lief nach jedem Upload und nach jedem Neustart
der ganze Dateibaum durch: 18.000 Dateien, 4 bis 35 s, in denen der
Zeitstrahl wartete.

Drei Stufen des Abgleichs:
  * leicht  — nach jedem Schreibvorgang des Servers: Ordnerliste, je Ordner
              Änderungszeit des Ordners und der album.json (rund 150
              Abfragen). Ein Ordner mit neuer Änderungszeit wird gelesen,
              eine geänderte album.json neu ausgewertet.
  * Ordner  — die Schreibstelle nennt den Ordner (invalidate_timeline_index
              (album_dir)): dort wird jede Datei geprüft. Nötig, wenn eine
              Datei an Ort und Stelle überschrieben wird — das ändert die
              Änderungszeit des Ordners nicht.
  * voll    — jede Datei jedes Ordners, im Hintergrund, frühestens alle
              _TTL_SECONDS und nur, wenn jemand den Zeitstrahl abruft
              (kein Zeitgeber: eine ruhende NAS bleibt in Ruhe). Findet,
              was an der API vorbei geändert wurde.

Was gelesen ist, steht zusätzlich in einer SQLite-Datei
(config.TIMELINE_INDEX_PATH). Das sind ABGELEITETE Daten: Die Wahrheit
bleiben die Dateien und die album.json. Die Datei darf jederzeit gelöscht
werden, sie entsteht beim nächsten Abruf neu; ist sie kaputt, wird sie
verworfen. Sie sorgt dafür, dass der Zeitstrahl nach einem Neustart sofort
da ist.

Ausgeliefert wird weiter aus dem Arbeitsspeicher (get_index gibt die
fertige, sortierte Liste zurück); die Datei ist das Gedächtnis dahinter.

Rückweg ohne neues Paket: MPD_TIMELINE_INDEX=ram in mpd.env — dann wird
nichts gemerkt und nichts geschrieben, jeder Abgleich liest alles neu
(Verhalten bis 3.0.540).
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import config
from core.exif import filename_datetime, get_photo_meta_cached
from core.thumb_pipeline import etag_for
from routers.deps import _MEDIA_EXTS, _PHOTO_EXTS

logger = logging.getLogger(__name__)

_TTL_SECONDS = 300  # Zugänge außerhalb der API spätestens nach 5 min sichtbar

_SKIP_DIRS = {"@eaDir", "#recycle"}

# Die Aenderungszeit eines Ordners oder einer album.json, die juenger ist
# als das, gilt noch nicht als verlaesslich: Die Uhr des Dateisystems
# tickt grob (Millisekunden), eine zweite Aenderung im selben Tick haette
# dieselbe Zeit und bliebe unbemerkt. Solche Ordner werden beim naechsten
# Mal noch einmal gelesen (dasselbe Vorgehen wie bei Git, „racy
# timestamps"). Fuer einzelne Mediendateien ist das nicht noetig, siehe
# _scan_files.
_RACY_NS = 2_000_000_000
_UNSICHER = -1       # gemerkte Aenderungszeit: nicht verlaesslich
_OHNE_JSON = -2      # Ordner hat keine album.json

_SCHEMA = 1

# Schuetzt das Verzeichnis der Bestaende, ihre Merker (dirty_*, checking,
# checked_at) und den Zeiger auf die fertige Liste. Wird nie ueber einen
# Abgleich hinweg gehalten — invalidate_timeline_index und die Pruefung
# „liegt ein frischer Stand vor?" laufen auf der Hauptschleife.
_lock = threading.Lock()


class _Bestand:
    """Ein Basis-Pfad mit allem, was ueber ihn bekannt ist. Der Shared-
    Bestand gilt fuer alle Nutzer, die persoenlichen je Home — der
    Schluessel ist einfach der Pfad."""

    def __init__(self, key: str):
        self.key = key
        # Derselbe Ordner kann unter zwei Schreibweisen erreichbar sein
        # (Verknuepfung, zweiter Mount): Die Schreibstellen loesen ihren
        # Pfad teils auf, der Zeitstrahl nicht. Verglichen wird deshalb
        # der Ordner selbst, nicht sein Name.
        self.ident = _ident(key)
        # Ein Abgleich zur selben Zeit; nur wer diese Sperre haelt, fasst
        # folders/files/refs an.
        self.lock = threading.Lock()
        self.loaded = False
        # album → (kind, dir_mtime_ns, json_mtime_ns, json_size)
        self.folders: Dict[str, tuple] = {}
        # album → {datei: (mtime_ns, size, dt, date_source, type, v)}
        self.files: Dict[str, Dict[str, tuple]] = {}
        # album mit album.json → {(zielordner, datei): (locked, resolution, blurhash)}
        self.refs: Dict[str, Dict[Tuple[str, str], tuple]] = {}
        # Die fertige Liste. Wird nie veraendert, nur ersetzt — wer sie
        # hat, darf sie ohne Sperre lesen.
        self.items: Optional[List[dict]] = None
        self.checked_at = 0.0          # letzter voller Abgleich
        self.dirty_light = False       # leichter Abgleich faellig
        self.dirty: set = set()        # Ordner, die ganz zu pruefen sind
        self.dirty_all = False         # voller Abgleich faellig
        self.checking = False          # Hintergrund-Abgleich laeuft


_bestaende: Dict[str, _Bestand] = {}
# Je Bestand ein gemeinsamer Auftrag fuer alle wartenden Abrufe
# (Hauptschleife; nur von dort angefasst).
_pending: Dict[str, "asyncio.Future"] = {}


def _ident(path) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _merken() -> bool:
    """False = Rueckweg MPD_TIMELINE_INDEX=ram: nichts wiederverwenden."""
    return getattr(config, "TIMELINE_INDEX_MODE", "sqlite") != "ram"


def _bestand(base) -> _Bestand:
    key = str(base)
    with _lock:
        b = _bestaende.get(key)
        if b is None:
            b = _bestaende[key] = _Bestand(key)
        return b


def invalidate_timeline_index(*album_dirs) -> None:
    """Nach jedem Schreibvorgang aufrufen: Der naechste Abruf gleicht ab,
    bevor er antwortet — der Nutzer muss seine eigene Aenderung (Upload,
    Einsortieren, Album-Save) sofort sehen.

    `album_dirs`: die Ordner, in denen Dateien geschrieben, ersetzt oder
    geloescht wurden. Angeben, wo immer der Ordner bekannt ist — nur dann
    wird eine an Ort und Stelle ueberschriebene Datei sofort bemerkt
    (sonst erst beim naechsten vollen Abgleich, siehe Modulkopf)."""
    merken = _merken()
    with _lock:
        for b in _bestaende.values():
            if merken:
                b.dirty_light = True
            else:
                b.dirty_all = True
        for d in album_dirs:
            p = Path(d)
            b = _bestaende.get(str(p.parent))
            if b is None:
                ident = _ident(p.parent)
                b = next((x for x in _bestaende.values()
                          if ident is not None and x.ident == ident), None)
            if b is not None:
                b.dirty.add(p.name)


# ---------------------------------------------------------------------------
# Die Datei
# ---------------------------------------------------------------------------

_db_lock = threading.Lock()
_db_conn: Optional[sqlite3.Connection] = None
_db_path: Optional[str] = None
_db_aus = False      # nach einem Fehler: fuer diesen Prozess ohne Datei weiter

_DDL = (
    """CREATE TABLE folders (
           base TEXT NOT NULL, album TEXT NOT NULL, kind TEXT NOT NULL,
           dir_mtime_ns INTEGER NOT NULL, json_mtime_ns INTEGER NOT NULL,
           json_size INTEGER NOT NULL,
           PRIMARY KEY (base, album)) WITHOUT ROWID""",
    """CREATE TABLE files (
           base TEXT NOT NULL, album TEXT NOT NULL, file TEXT NOT NULL,
           mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, dt TEXT NOT NULL,
           date_source TEXT NOT NULL, type TEXT NOT NULL, v TEXT NOT NULL,
           PRIMARY KEY (base, album, file)) WITHOUT ROWID""",
    """CREATE TABLE refs (
           base TEXT NOT NULL, json_album TEXT NOT NULL, target TEXT NOT NULL,
           file TEXT NOT NULL, locked INTEGER NOT NULL, resolution TEXT,
           blurhash TEXT,
           PRIMARY KEY (base, json_album, target, file)) WITHOUT ROWID""",
)


def _db_open() -> sqlite3.Connection:
    """Verbindung holen (unter _db_lock). Eine kaputte oder fremde Datei
    wird einmal verworfen und neu angelegt — es sind abgeleitete Daten."""
    global _db_conn, _db_path
    path = str(config.TIMELINE_INDEX_PATH)
    if _db_conn is not None and _db_path == path:
        return _db_conn
    if _db_conn is not None:
        try:
            _db_conn.close()
        except sqlite3.Error:
            pass
        _db_conn = None
    last: Optional[Exception] = None
    for versuch in (1, 2):
        conn = None
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            if conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA:
                with conn:
                    for t in ("folders", "files", "refs"):
                        conn.execute(f"DROP TABLE IF EXISTS {t}")
                    for ddl in _DDL:
                        conn.execute(ddl)
                    conn.execute(f"PRAGMA user_version = {_SCHEMA}")
            conn.execute("SELECT count(*) FROM folders").fetchone()
            _db_conn, _db_path = conn, path
            return conn
        except (sqlite3.Error, OSError) as e:
            last = e
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if versuch == 1:
                logger.warning("Timeline index: Datei %s unbrauchbar (%s) — wird neu angelegt", path, e)
                for ext in ("", "-wal", "-shm"):
                    try:
                        os.unlink(path + ext)
                    except OSError:
                        pass
    raise last if last is not None else sqlite3.Error("unbekannt")


def _db_do(fn, default=None):
    """`fn(conn)` in einer Transaktion. Scheitert die Datei, laeuft der
    Index fuer diesen Prozess ohne sie weiter — er verliert dann nur den
    schnellen Start nach dem naechsten Neustart."""
    global _db_aus, _db_conn
    if _db_aus or not _merken():
        return default
    with _db_lock:
        try:
            conn = _db_open()
            with conn:
                return fn(conn)
        except (sqlite3.Error, OSError) as e:
            _db_aus = True
            logger.warning("Timeline index: Datei nicht benutzbar (%s) — weiter ohne sie", e)
            if _db_conn is not None:
                try:
                    _db_conn.close()
                except sqlite3.Error:
                    pass
                _db_conn = None
            return default


def _laden(b: _Bestand) -> None:
    """Gemerkten Stand eines Bestands aus der Datei holen."""
    t0 = time.monotonic()

    def q(conn):
        folders = {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(
            "SELECT album, kind, dir_mtime_ns, json_mtime_ns, json_size "
            "FROM folders WHERE base = ?", (b.key,))}
        files: Dict[str, Dict[str, tuple]] = {}
        for album, name, mt, size, dt, src, typ, v in conn.execute(
                "SELECT album, file, mtime_ns, size, dt, date_source, type, v "
                "FROM files WHERE base = ?", (b.key,)):
            files.setdefault(album, {})[name] = (mt, size, dt, src, typ, v)
        refs: Dict[str, Dict[Tuple[str, str], tuple]] = {}
        for ja, target, name, locked, res, bh in conn.execute(
                "SELECT json_album, target, file, locked, resolution, blurhash "
                "FROM refs WHERE base = ?", (b.key,)):
            refs.setdefault(ja, {})[(target, name)] = (
                bool(locked), json.loads(res) if res else None, bh)
        return folders, files, refs

    got = _db_do(q)
    if not got or not got[0]:
        return
    folders, files, refs = got
    b.folders = folders
    # Nur was zu einem bekannten Ordner gehoert — der Rest waere ein
    # Ueberbleibsel einer abgebrochenen Schreibrunde.
    b.files = {a: f for a, f in files.items() if a in folders}
    b.refs = {a: r for a, r in refs.items() if a in folders}
    logger.info("Timeline index: %s — %d Dateien aus dem Gedaechtnis in %.1fs",
                b.key, sum(len(f) for f in b.files.values()), time.monotonic() - t0)


class _Aenderungen:
    """Was ein Abgleich in die Datei nachzutragen hat."""

    def __init__(self):
        self.weg: List[str] = []                       # Ordner verschwunden
        self.folders: Dict[str, tuple] = {}
        self.files: Dict[str, Tuple[list, list]] = {}  # album → (neu/geaendert, entfallen)
        self.refs: Dict[str, dict] = {}                # album → Referenzen (ganz ersetzen)

    def leer(self) -> bool:
        return not (self.weg or self.folders or self.files or self.refs)


def _schreiben(b: _Bestand, ae: _Aenderungen) -> None:
    if ae.leer():
        return

    def w(conn):
        k = b.key
        for album in ae.weg:
            conn.execute("DELETE FROM folders WHERE base = ? AND album = ?", (k, album))
            conn.execute("DELETE FROM files WHERE base = ? AND album = ?", (k, album))
            conn.execute("DELETE FROM refs WHERE base = ? AND json_album = ?", (k, album))
        conn.executemany(
            "INSERT OR REPLACE INTO folders VALUES (?, ?, ?, ?, ?, ?)",
            [(k, a, *row) for a, row in ae.folders.items()])
        for album, (neu, entfallen) in ae.files.items():
            conn.executemany(
                "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(k, album, name, *row) for name, row in neu])
            conn.executemany(
                "DELETE FROM files WHERE base = ? AND album = ? AND file = ?",
                [(k, album, name) for name in entfallen])
        for album, refs in ae.refs.items():
            conn.execute("DELETE FROM refs WHERE base = ? AND json_album = ?", (k, album))
            conn.executemany(
                "INSERT OR REPLACE INTO refs VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(k, album, target, name, int(locked),
                  json.dumps(res) if res else None, bh)
                 for (target, name), (locked, res, bh) in refs.items()])

    _db_do(w)


# ---------------------------------------------------------------------------
# Lesen
# ---------------------------------------------------------------------------

def _resolve_datetime(f: Path, album_dir: Path) -> Tuple[datetime, str]:
    dt = filename_datetime(f.name)
    if dt:
        return dt, "filename"
    # EXIF aus dem persistenten Album-Cache (tagesgenau). Für Videos
    # schlägt der EXIF-Versuch einmal fehl und wird als None gecacht.
    try:
        meta = get_photo_meta_cached(f, album_dir)
        if meta.get("date"):
            d = meta["date"]
            return datetime(d.year, d.month, d.day), "exif"
    except Exception as e:
        logger.debug("Timeline EXIF error %s/%s: %s", album_dir.name, f.name, e)
    return datetime.fromtimestamp(f.stat().st_mtime), "mtime"


def _parse_refs(album_json: str, album: str) -> Dict[Tuple[str, str], tuple]:
    """Referenzen einer album.json: {(zielordner, datei): (locked,
    resolution, blurhash)}. Schluessel ist der AUFGELOESTE Ort der Datei
    (source_album beachtet). locked: nur True, wenn JEDE Referenz gesperrt
    ist — sobald eine Referenz sichtbar ist, gilt die Datei als sichtbar."""
    try:
        with open(album_json, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as e:
        logger.warning("Timeline: album.json unlesbar (%s): %s", album, e)
        return {}
    out: Dict[Tuple[str, str], list] = {}
    for elem in data.get("elements", []):
        if elem.get("type") not in ("photo", "video") or not elem.get("file"):
            continue
        target = elem.get("source_album") or album
        ref = out.setdefault((target, elem["file"]), [True, None, None])
        if not elem.get("locked"):
            ref[0] = False
        if elem.get("resolution") and not ref[1]:
            ref[1] = elem["resolution"]
        if elem.get("blurhash") and not ref[2]:
            ref[2] = elem["blurhash"]
    return {k: tuple(v) for k, v in out.items()}


def _scan_files(d: str, old: Dict[str, tuple]):
    """Mediendateien eines Ordners. Was nach Aenderungszeit und Groesse
    unveraendert ist, wird aus `old` uebernommen, ohne die Datei anzufassen.
    Das genuegt: Alles, was je Datei gemerkt wird, folgt aus Name und
    Aenderungszeit (der Zeitpunkt aus dem Namen, dem EXIF-Cache je
    Dateiname oder der Aenderungszeit; die Versionsmarke aus Pfad und
    Aenderungszeit).
    → (dateien, nachzutragen, inhalt_geaendert, neu_bestimmt)"""
    album_dir = Path(d)
    new: Dict[str, tuple] = {}
    nachtrag: list = []
    geaendert = False
    gelesen = 0
    with os.scandir(d) as it:
        for e in it:
            name = e.name
            if name.startswith("."):
                continue
            suffix = Path(name).suffix.lower()
            if suffix not in _MEDIA_EXTS:
                continue
            try:
                if not e.is_file():
                    continue
                st = e.stat()
            except OSError:
                continue
            prev = old.get(name)
            if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                new[name] = prev
                continue
            f = album_dir / name
            try:
                dt, source = _resolve_datetime(f, album_dir)
                v = etag_for(f)[:16]
            except OSError:
                continue   # zwischen Auflisten und Lesen verschwunden
            gelesen += 1
            row = (st.st_mtime_ns, st.st_size, dt.strftime("%Y-%m-%dT%H:%M:%S"), source,
                   "photo" if suffix in _PHOTO_EXTS else "video", v)
            if prev is None or prev[2:] != row[2:]:
                geaendert = True
            nachtrag.append((name, row))
            new[name] = row
    return new, nachtrag, geaendert, gelesen


def _abgleich(b: _Bestand, voll: bool, dirty: set, merken: bool):
    """Den gemerkten Stand mit dem Dateisystem abgleichen (Stufen siehe
    Modulkopf). Aufrufer haelt b.lock. → (liste_geaendert, alle_ordner_
    geprueft, ordner_gelesen, dateien_neu_bestimmt)"""
    ae = _Aenderungen()
    geaendert = False
    alle = True
    n_ordner = n_dateien = 0

    names: List[str] = []
    with os.scandir(b.key) as it:
        for e in it:
            if e.name in _SKIP_DIRS or e.name.startswith("."):
                continue
            try:
                if e.is_dir():
                    names.append(e.name)
            except OSError:
                continue
    names.sort()
    vorhanden = set(names)

    for album in [a for a in b.folders if a not in vorhanden]:
        del b.folders[album]
        b.files.pop(album, None)
        b.refs.pop(album, None)
        ae.weg.append(album)
        geaendert = True

    for album in names:
        d = os.path.join(b.key, album)
        now_ns = time.time_ns()
        # Erst die Zeiten nehmen, dann lesen: Was WAEHREND des Lesens
        # dazukommt, aendert die Zeit danach und faellt beim naechsten
        # Abgleich auf.
        try:
            dir_mt = os.stat(d).st_mtime_ns
        except OSError:
            continue
        aj = os.path.join(d, "album.json")
        try:
            st = os.stat(aj)
            jm, js = (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else (_OHNE_JSON, 0)
        except OSError:
            jm, js = _OHNE_JSON, 0
        hat_json = jm != _OHNE_JSON
        # Ordnerart (08.09.2026): "album" = hat album.json, "durchlauf" =
        # nackte Jahreszahl ohne album.json (Sammelordner der Kamera),
        # "folder" = weder noch — ein kopierter Ordner, der auf „Album
        # hinzufuegen" wartet. Die Durchlauf-Ansicht zeigt nur die ersten
        # beiden; die dritte Art ist ein fertiges Album, kein Rest.
        kind = "album" if hat_json else (
            "durchlauf" if re.fullmatch(r"\d{4}", album) else "folder")
        old = b.folders.get(album) if merken else None

        if hat_json:
            if old is None or (old[2], old[3]) != (jm, js):
                refs = _parse_refs(aj, album)
                if refs != b.refs.get(album, {}):
                    geaendert = True
                b.refs[album] = refs
                ae.refs[album] = refs
        elif album in b.refs:
            if b.refs.pop(album):
                geaendert = True
            ae.refs[album] = {}

        if voll or old is None or album in dirty or old[1] != dir_mt:
            n_ordner += 1
            alt = b.files.get(album, {})
            neu, nachtrag, inhalt, gelesen = _scan_files(d, alt if merken else {})
            n_dateien += gelesen
            entfallen = [n for n in alt if n not in neu]
            if inhalt or entfallen or not merken:
                geaendert = True
            b.files[album] = neu
            if nachtrag or entfallen:
                ae.files[album] = (nachtrag, entfallen)
        else:
            alle = False

        known = b.folders.get(album)
        if known is not None and known[0] != kind:
            geaendert = True
        row = (kind,
               _UNSICHER if now_ns - dir_mt < _RACY_NS else dir_mt,
               _UNSICHER if hat_json and now_ns - jm < _RACY_NS else jm,
               js)
        if row != known:
            b.folders[album] = row
            ae.folders[album] = row

    if merken:
        _schreiben(b, ae)
    return geaendert, alle, n_ordner, n_dateien


def _zusammenbauen(b: _Bestand) -> List[dict]:
    """Die Liste, die ausgeliefert wird: jede Datei mit dem, was die
    album.json ueber sie sagen, absteigend nach Aufnahmezeitpunkt."""
    merged: Dict[Tuple[str, str], list] = {}
    for album in sorted(b.refs):
        for key, (locked, res, bh) in b.refs[album].items():
            cur = merged.get(key)
            if cur is None:
                merged[key] = [locked, res, bh]
                continue
            if not locked:
                cur[0] = False
            if res and not cur[1]:
                cur[1] = res
            if bh and not cur[2]:
                cur[2] = bh

    items: List[dict] = []
    for album, files in b.files.items():
        kind = b.folders[album][0] if album in b.folders else "folder"
        for name, (_mt, _size, dt, source, typ, v) in files.items():
            ref = merged.get((album, name))
            items.append({
                "dt"         : dt,
                "date_source": source,
                "album"      : album,
                "folder"     : kind,
                "file"       : name,
                "type"       : typ,
                "referenced" : ref is not None,
                "locked"     : bool(ref[0]) if ref else False,
                "resolution" : ref[1] if ref else None,
                "blurhash"   : ref[2] if ref else None,
                # Kurz-Cache-Schlüssel → immutable-Thumb-URLs (?v=)
                "v"          : v,
            })
    items.sort(key=lambda i: (i["dt"], i["album"], i["file"]), reverse=True)
    return items


# ---------------------------------------------------------------------------
# Ablauf
# ---------------------------------------------------------------------------

def _faellig(b: _Bestand) -> bool:
    return b.items is None or b.dirty_all or b.dirty_light or bool(b.dirty)


def _lauf(b: _Bestand, voll: bool) -> List[dict]:
    """Ein Abgleich samt Uebernahme. Aufrufer haelt b.lock."""
    t0 = time.monotonic()
    merken = _merken()
    with _lock:
        vorher = (b.dirty_all, set(b.dirty), b.dirty_light)
        voll = voll or b.dirty_all or not merken
        b.dirty_all = False
        b.dirty_light = False
        b.dirty = set()
    try:
        erster = not b.loaded
        if erster:
            if merken:
                _laden(b)
            b.loaded = True
        geaendert, alle, n_ordner, n_dateien = _abgleich(b, voll, vorher[1], merken)
        items = _zusammenbauen(b) if (geaendert or b.items is None) else b.items
    except BaseException:
        # Nichts verlieren: Was faellig war, bleibt faellig.
        with _lock:
            b.dirty_all = b.dirty_all or vorher[0]
            b.dirty |= vorher[1]
            b.dirty_light = b.dirty_light or vorher[2]
        raise
    with _lock:
        b.items = items
        if alle:
            b.checked_at = time.time()
    if voll or erster or n_ordner:
        logger.info(
            "Timeline index: %s — %d items, %s in %.1fs (%d Ordner gelesen, %d Dateien neu bestimmt)",
            b.key, len(items), "voller Abgleich" if alle else "Abgleich",
            time.monotonic() - t0, n_ordner, n_dateien)
    return items


def _abgleich_sync(b: _Bestand) -> List[dict]:
    """Abgleichen und die Liste liefern — je Bestand nur EINER zur selben
    Zeit. Wer dazukommt, wartet und nimmt das Ergebnis des laufenden
    Abgleichs (31.12.2026: acht Abrufe bauten denselben Index zugleich,
    jeder 34 bis 35 s)."""
    with b.lock:
        items: List[dict] = []
        for _ in range(3):
            with _lock:
                if not _faellig(b):
                    return b.items
            items = _lauf(b, voll=False)
            # Wurde waehrenddessen geschrieben, noch einmal — der Abruf
            # soll die Aenderung sehen. Nach drei Anlaeufen gilt der
            # letzte Stand fuer diesen Abruf.
        return items


def _pruefen_im_hintergrund(b: _Bestand) -> None:
    with _lock:
        if b.checking:
            return
        b.checking = True

    def _job():
        try:
            with b.lock:
                _lauf(b, voll=True)
        except Exception as e:
            logger.error("Timeline index: Abgleich fehlgeschlagen (%s): %s", b.key, e)
        finally:
            with _lock:
                b.checking = False

    threading.Thread(target=_job, name="timeline-check", daemon=True).start()


def _frisch(b: _Bestand) -> Optional[List[dict]]:
    """Die Liste, wenn kein Abgleich VOR der Antwort noetig ist. Ist der
    letzte volle Abgleich zu lange her, laeuft er im Hintergrund an — der
    Abruf wartet nicht darauf (dort wartet niemand auf frische Daten)."""
    with _lock:
        if _faellig(b):
            return None
        items = b.items
        alt = time.time() - b.checked_at >= _TTL_SECONDS
    if alt:
        _pruefen_im_hintergrund(b)
    return items


def get_index(base: Path) -> List[dict]:
    """Index für einen Space holen. Blockiert, wenn vorher abgeglichen
    werden muss — aus einer Route get_index_async nehmen."""
    b = _bestand(base)
    items = _frisch(b)
    if items is not None:
        return items
    items = _abgleich_sync(b)
    _frisch(b)     # stoesst den vollen Abgleich an, falls er aussteht
    return items


async def get_index_async(base: Path) -> List[dict]:
    """Wie get_index, fuer Routen. Liegt ein Stand vor, kostet der Aufruf
    nichts. Muss abgeglichen werden, teilen sich alle wartenden Abrufe
    EINEN Thread: sonst belegte jeder einen Platz im kleinen Thread-Vorrat
    der Hauptschleife (acht bei vier Kernen), und fuer Alben und Bilder
    blieb waehrenddessen keiner uebrig."""
    b = _bestand(base)
    items = _frisch(b)
    if items is not None:
        return items

    key = b.key
    loop = asyncio.get_running_loop()
    fut = _pending.get(key)
    if fut is None or fut.done() or fut.get_loop() is not loop:
        fut = asyncio.ensure_future(asyncio.to_thread(get_index, base))
        _pending[key] = fut

        def _fertig(f, k=key):
            if _pending.get(k) is f:
                _pending.pop(k, None)
            if not f.cancelled():
                f.exception()  # abgeholt, auch wenn niemand mehr wartet

        fut.add_done_callback(_fertig)
    # shield: bricht ein Client ab, laeuft der Abgleich fuer die anderen weiter.
    return await asyncio.shield(fut)


def prewarm(base: Path) -> None:
    """Beim Start aufrufen: Stand laden und abgleichen, bevor jemand den
    Zeitstrahl oeffnet. Fehler sind hier nie fatal."""
    try:
        if Path(base).is_dir():
            get_index(base)
    except Exception as e:
        logger.warning("Timeline index: Vorwaermen uebersprungen (%s): %s", base, e)


def _reset_for_tests() -> None:
    """Alles vergessen, was im Prozess steht (nicht die Datei)."""
    global _db_conn, _db_path, _db_aus
    with _lock:
        _bestaende.clear()
    _pending.clear()
    with _db_lock:
        if _db_conn is not None:
            try:
                _db_conn.close()
            except sqlite3.Error:
                pass
        _db_conn, _db_path, _db_aus = None, None, False
