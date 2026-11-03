"""
core/trails_store.py
MPD Trails — Standorthistorie-Store (Phase 1, 09/2026).

Briefing: docs/specs/`TRAILS.md`. Trails ersetzt Dawarich als Speicher
der lückenlosen Standorthistorie: OwnTracks liefert direkt an MPD ein,
die Vergangenheit kommt per Importer (Phase 2).

Aufbau — bewusst anders als core/notifydb.py:
- **Eine SQLite-Datei pro Nutzer** (`<TRAILS_DIR>/<user>.sqlite`).
  Standortdaten sind die sensibelsten Daten in MPD: Die Datei-Grenze
  macht Querzugriffe durch Programmierfehler unmöglich, „lösche meine
  Daten" ist ein Dateilöschen, und jeder Nutzer hat sein eigenes
  Schreibschloss.
- **Maximale Datentreue** („Angebot vor Nutzung", 03.09.2026):
  jede eingehende Nachricht wird unverändert als JSON in `raw`
  mitgespeichert; die normalisierten Spalten sind nur der Index darauf.
  Nicht-Standort-Nachrichten (transition, waypoint, lwt …) landen in
  `events`, nie im Papierkorb.
- **Abgeleitetes getrennt**: visits/activities/places sind aus den
  Punkten (bzw. aus Importen) neu berechenbar — bessere Algorithmen
  kosten später keinen Neuimport.
- **Dateien bleiben die Wahrheit**: pro Nutzer und Monat ein Zeilen-JSON
  (`export/<user>/YYYY-MM.jsonl.gz`, eine Zeile je Punkt/Ereignis),
  nächtlich für geänderte Monate neu geschrieben. Der Store ist daraus
  jederzeit neu aufbaubar (`import_months()`); das Dateibackup nimmt die
  Exporte mit.
  Seit dem 15.09.2026 trägt jede Zeile ihre **Spalten**, nicht nur die
  Originalnachricht. Vorher stimmte „neu aufbaubar" nur für OwnTracks:
  Dort stehen Breite und Länge in der Nachricht selbst, bei Google und
  Dawarich nicht — deren Punkte wären aus dem Archiv nicht
  zurückzuholen gewesen. Ältere Dateien liest `import_months()` weiter
  und rechnet nach, soweit es geht.
  Gepackt seit dem 14.09.2026 — Zeilen-JSON aus Standortpunkten schrumpft
  dabei etwa um den Faktor 8, und an „auch in zehn Jahren lesbar" ändert
  gzip nichts. Ungepackte Altbestände werden beim nächsten Export-Lauf
  einmalig nachgezogen (`compress_legacy_exports`).

Skalierung: ~1 Mio. Punkte/Jahr/Nutzer (OwnTracks im Move-Modus) sind
für SQLite mit WAL und Zeitindex Alltag; ein Wechsel auf Postgres bliebe
hinter dieser Modul-Schnittstelle möglich, ist aber für einen
Familien-Heimserver nicht nötig (Entscheidung 04.09.2026).
"""

import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import config

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Rohpunkte. source: 'owntracks' | 'google' | 'dawarich' | 'gpx:<datei>' …
-- tst = Unix-Sekunden UTC; tz_offset = Minuten zur Lokalzeit, falls die
-- Quelle das liefert (Google-Segmente), sonst NULL.
CREATE TABLE IF NOT EXISTS points (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    source    TEXT    NOT NULL,
    device    TEXT    NOT NULL DEFAULT '',
    tst       INTEGER NOT NULL,
    tz_offset INTEGER,
    lat       REAL    NOT NULL,
    lon       REAL    NOT NULL,
    alt       REAL,
    acc       REAL,
    vacc      REAL,
    vel       REAL,
    cog       REAL,
    batt      INTEGER,
    bs        INTEGER,
    conn      TEXT,
    trigger   TEXT,
    motion    TEXT,
    country   TEXT,
    city      TEXT,
    geo       TEXT,
    raw       TEXT    NOT NULL,
    received  REAL    NOT NULL,
    UNIQUE(source, device, tst)
);
CREATE INDEX IF NOT EXISTS idx_points_tst    ON points(tst);
CREATE INDEX IF NOT EXISTS idx_points_latlon ON points(lat, lon);

-- Nicht-Standort-Nachrichten (OwnTracks transition/waypoint/lwt/…).
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    source   TEXT    NOT NULL,
    device   TEXT    NOT NULL DEFAULT '',
    tst      INTEGER NOT NULL,
    type     TEXT    NOT NULL,
    raw      TEXT    NOT NULL,
    received REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_tst ON events(tst);

-- Besuche (Google visit-Segmente, Dawarich visits, später eigene Erkennung).
CREATE TABLE IF NOT EXISTS visits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    tz_offset   INTEGER,
    lat         REAL,
    lon         REAL,
    place_ref   TEXT,
    place_name  TEXT,
    semantic    TEXT,
    probability REAL,
    raw         TEXT NOT NULL,
    UNIQUE(source, start_ts)
);
CREATE INDEX IF NOT EXISTS idx_visits_start ON visits(start_ts);

-- Wege/Aktivitäten (Google activity-Segmente, Dawarich tracks).
CREATE TABLE IF NOT EXISTS activities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    tz_offset   INTEGER,
    start_lat   REAL, start_lon REAL,
    end_lat     REAL, end_lon   REAL,
    distance_m  REAL,
    type        TEXT,
    probability REAL,
    raw         TEXT NOT NULL,
    UNIQUE(source, start_ts)
);
CREATE INDEX IF NOT EXISTS idx_activities_start ON activities(start_ts);

-- Orte (Google placeId, Dawarich places mit Geocoder-Antwort).
CREATE TABLE IF NOT EXISTS places (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    source   TEXT NOT NULL,
    ext_id   TEXT NOT NULL,
    name     TEXT,
    lat      REAL,
    lon      REAL,
    city     TEXT,
    country  TEXT,
    geo      TEXT,
    raw      TEXT NOT NULL DEFAULT '{}',
    UNIQUE(source, ext_id)
);

-- Segmente einer Quelle, die mehrere Punkte umfassen (Google timelinePath:
-- ein Zwei-Stunden-Fenster mit allen Punkten). Einmal je Segment statt je
-- Punkt — die Punkte tragen nur ihren eigenen Eintrag als raw.
CREATE TABLE IF NOT EXISTS segments (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    source    TEXT    NOT NULL,
    kind      TEXT    NOT NULL,
    start_ts  INTEGER NOT NULL,
    end_ts    INTEGER NOT NULL,
    tz_offset INTEGER,
    raw       TEXT    NOT NULL,
    UNIQUE(source, kind, start_ts)
);
CREATE INDEX IF NOT EXISTS idx_segments_start ON segments(start_ts);

-- Aufzeichnungsgeräte. token_hash: sha256 des Ingest-Tokens (Klartext
-- gibt es nur einmal bei der Anlage), NULL = Gerät nur implizit bekannt.
CREATE TABLE IF NOT EXISTS devices (
    device_id  TEXT PRIMARY KEY,
    name       TEXT,
    token_hash TEXT,
    created    REAL NOT NULL,
    last_seen  REAL,
    last_tst   INTEGER
);
"""

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

_global_lock = threading.Lock()
_conns: Dict[str, sqlite3.Connection] = {}
_locks: Dict[str, threading.Lock] = {}


# ---------------------------------------------------------------------------
# Verbindungen
# ---------------------------------------------------------------------------

def _safe_name(user: str) -> str:
    """Nutzername → Dateiname. Nutzernamen sind laut users_admin
    ^[a-z][a-z0-9._-]{1,31}$; alles andere wird ersetzt und mit einem
    Hash-Suffix kollisionsfrei gehalten."""
    clean = _SAFE_NAME.sub("_", user)
    if clean == user:
        return user
    return f"{clean}-{hashlib.sha1(user.encode()).hexdigest()[:8]}"


def db_path(user: str) -> Path:
    return Path(config.TRAILS_DIR) / f"{_safe_name(user)}.sqlite"


def export_dir(user: str) -> Path:
    return Path(config.TRAILS_DIR) / "export" / _safe_name(user)


def snapshot_dir(user: str) -> Path:
    return Path(config.TRAILS_DIR) / "snapshot" / _safe_name(user)


def has_store(user: str) -> bool:
    return db_path(user).exists()


def _lock(user: str) -> threading.Lock:
    with _global_lock:
        lk = _locks.get(user)
        if lk is None:
            lk = _locks[user] = threading.Lock()
        return lk


def _conn(user: str) -> sqlite3.Connection:
    with _global_lock:
        c = _conns.get(user)
        if c is not None:
            return c
        path = db_path(user)
        path.parent.mkdir(parents=True, exist_ok=True)
        # timeout: Importer (eigener Prozess) und Server schreiben parallel.
        c = sqlite3.connect(str(path), check_same_thread=False,
                            isolation_level=None, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(_SCHEMA)
        _migrate(c)
        c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', ?)",
                  (str(SCHEMA_VERSION),))
        try:
            path.chmod(0o600)
        except Exception as e:
            logger.warning("chmod 0600 on %s failed: %s", path, e)
        logger.info("Trails store opened: %s", path)
        _conns[user] = c
        return c


def _migrate(c: sqlite3.Connection) -> None:
    """Schema-Nachzügler, idempotent. v1→v2 (04.09.2026): events bekommen
    einen Eindeutigkeitsschlüssel (Importer-Neuläufe hatten Übergangs-
    meldungen verdoppelt) — vorher vorhandene Doppel werden bereinigt."""
    row = c.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    version = int(row["value"]) if row else SCHEMA_VERSION
    if version < 2:
        c.execute("""DELETE FROM events WHERE id NOT IN (
                       SELECT MIN(id) FROM events GROUP BY source, device, tst, type, raw)""")
    c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_events_key
                 ON events(source, device, tst, type, raw)""")
    # v3 (08.09.2026): eigener Ortsname. Getrennt vom OSM-/Dawarich-Namen,
    # damit der Nachtlauf ihn nie ueberschreibt — „Zuhause" bleibt
    # „Zuhause", auch wenn OSM morgen „Hauptstrasse 12" liefert.
    cols = {r["name"] for r in c.execute("PRAGMA table_info(places)")}
    if "custom_name" not in cols:
        c.execute("ALTER TABLE places ADD COLUMN custom_name TEXT")
    if version < SCHEMA_VERSION:
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema', ?)",
                  (str(SCHEMA_VERSION),))


def close_all() -> None:
    """Für Tests/Shutdown."""
    with _global_lock:
        for c in _conns.values():
            try:
                c.close()
            except Exception:
                pass
        _conns.clear()


def list_store_users() -> List[str]:
    """Nutzer, für die eine Store-Datei existiert (Dateiname = Nutzername,
    solange der Name dateisicher war — der Normalfall)."""
    d = Path(config.TRAILS_DIR)
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.sqlite"))


# ---------------------------------------------------------------------------
# Hilfen
# ---------------------------------------------------------------------------

def _num(v) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v) -> Optional[int]:
    f = _num(v)
    return int(f) if f is not None else None


def _month_key(tst: int, tz_offset: Optional[int] = None) -> str:
    off = timedelta(minutes=tz_offset or 0)
    return (datetime.fromtimestamp(tst, timezone.utc) + off).strftime("%Y-%m")


def _mark_dirty(c: sqlite3.Connection, month: str) -> None:
    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, '1')",
              (f"dirty:{month}",))


# ---------------------------------------------------------------------------
# Ingest (OwnTracks)
# ---------------------------------------------------------------------------

def ingest_owntracks(user: str, device: str, msg: dict,
                     source: str = "owntracks") -> str:
    """Eine OwnTracks-Nachricht ablegen. Rückgabe: 'point' | 'event' |
    'dup' | 'ignored'. Idempotent über (source, device, tst)."""
    if not isinstance(msg, dict):
        return "ignored"
    mtype = str(msg.get("_type") or "")
    now = time.time()
    c = _conn(user)
    raw = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
    tst = _int(msg.get("tst"))
    with _lock(user):
        if mtype == "location":
            lat, lon = _num(msg.get("lat")), _num(msg.get("lon"))
            if tst is None or lat is None or lon is None:
                return "ignored"
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return "ignored"
            cur = c.execute(
                """INSERT OR IGNORE INTO points
                   (source, device, tst, lat, lon, alt, acc, vacc, vel, cog,
                    batt, bs, conn, trigger, motion, raw, received)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (source, device, tst, lat, lon,
                 _num(msg.get("alt")), _num(msg.get("acc")), _num(msg.get("vac")),
                 _num(msg.get("vel")), _num(msg.get("cog")),
                 _int(msg.get("batt")), _int(msg.get("bs")),
                 str(msg["conn"]) if msg.get("conn") is not None else None,
                 str(msg["t"]) if msg.get("t") is not None else None,
                 str(msg["m"]) if msg.get("m") is not None else None,
                 raw, now))
            if cur.rowcount == 0:
                return "dup"
            _mark_dirty(c, _month_key(tst))
            c.execute(
                """INSERT INTO devices(device_id, name, created, last_seen, last_tst)
                   VALUES(?, NULL, ?, ?, ?)
                   ON CONFLICT(device_id) DO UPDATE SET
                     last_seen = excluded.last_seen,
                     last_tst  = MAX(COALESCE(devices.last_tst, 0), excluded.last_tst)""",
                (device, now, now, tst))
            return "point"
        if not mtype:
            return "ignored"
        cur = c.execute(
            "INSERT OR IGNORE INTO events(source, device, tst, type, raw, received) VALUES(?,?,?,?,?,?)",
            (source, device, tst if tst is not None else int(now), mtype, raw, now))
        if cur.rowcount == 0:
            return "dup"
        _mark_dirty(c, _month_key(tst if tst is not None else int(now)))
        return "event"


def insert_points(user: str, rows: Iterable[dict]) -> int:
    """Massen-Einfügen für Importer (Phase 2). Jede Zeile: source, device
    (optional), tst, lat, lon, optional alt/acc/vacc/vel/cog/batt/bs/conn/
    trigger/motion/tz_offset/country/city/geo, raw (dict oder str).
    Rückgabe: Anzahl neu eingefügter Punkte (Duplikate zählen nicht)."""
    c = _conn(user)
    now = time.time()
    n = 0
    months = set()
    with _lock(user):
        c.execute("BEGIN")
        try:
            for r in rows:
                raw = r.get("raw", {})
                if not isinstance(raw, str):
                    raw = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
                geo = r.get("geo")
                if geo is not None and not isinstance(geo, str):
                    geo = json.dumps(geo, ensure_ascii=False, separators=(",", ":"))
                cur = c.execute(
                    """INSERT OR IGNORE INTO points
                       (source, device, tst, tz_offset, lat, lon, alt, acc, vacc, vel,
                        cog, batt, bs, conn, trigger, motion, country, city, geo,
                        raw, received)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (r["source"], r.get("device", ""), int(r["tst"]), _int(r.get("tz_offset")),
                     float(r["lat"]), float(r["lon"]),
                     _num(r.get("alt")), _num(r.get("acc")), _num(r.get("vacc")),
                     _num(r.get("vel")), _num(r.get("cog")),
                     _int(r.get("batt")), _int(r.get("bs")),
                     r.get("conn"), r.get("trigger"), r.get("motion"),
                     r.get("country"), r.get("city"), geo, raw, now))
                if cur.rowcount:
                    n += 1
                    months.add(_month_key(int(r["tst"]), _int(r.get("tz_offset"))))
            for m in months:
                _mark_dirty(c, m)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    return n


def _bulk(user: str, sql: str, rows: Iterable[tuple]) -> int:
    c = _conn(user)
    n = 0
    with _lock(user):
        c.execute("BEGIN")
        try:
            for r in rows:
                if c.execute(sql, r).rowcount:
                    n += 1
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    return n


def _json(v) -> str:
    if v is None:
        return "{}"
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def insert_visits(user: str, rows: Iterable[dict]) -> int:
    """Importer: source, start_ts, end_ts, optional tz_offset, lat, lon,
    place_ref, place_name, semantic, probability, raw. Idempotent über
    (source, start_ts)."""
    return _bulk(user,
        """INSERT OR IGNORE INTO visits
           (source, start_ts, end_ts, tz_offset, lat, lon, place_ref, place_name,
            semantic, probability, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ((r["source"], int(r["start_ts"]), int(r["end_ts"]), _int(r.get("tz_offset")),
          _num(r.get("lat")), _num(r.get("lon")), r.get("place_ref"), r.get("place_name"),
          r.get("semantic"), _num(r.get("probability")), _json(r.get("raw")))
         for r in rows))


def insert_activities(user: str, rows: Iterable[dict]) -> int:
    """Importer: source, start_ts, end_ts, optional tz_offset, start_lat/lon,
    end_lat/lon, distance_m, type, probability, raw. Idempotent über
    (source, start_ts)."""
    return _bulk(user,
        """INSERT OR IGNORE INTO activities
           (source, start_ts, end_ts, tz_offset, start_lat, start_lon, end_lat, end_lon,
            distance_m, type, probability, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        ((r["source"], int(r["start_ts"]), int(r["end_ts"]), _int(r.get("tz_offset")),
          _num(r.get("start_lat")), _num(r.get("start_lon")),
          _num(r.get("end_lat")), _num(r.get("end_lon")),
          _num(r.get("distance_m")), r.get("type"), _num(r.get("probability")),
          _json(r.get("raw")))
         for r in rows))


def insert_segments(user: str, rows: Iterable[dict]) -> int:
    """Importer: source, kind, start_ts, end_ts, optional tz_offset, raw.
    Idempotent über (source, kind, start_ts)."""
    return _bulk(user,
        """INSERT OR IGNORE INTO segments
           (source, kind, start_ts, end_ts, tz_offset, raw) VALUES (?,?,?,?,?,?)""",
        ((r["source"], r["kind"], int(r["start_ts"]), int(r["end_ts"]),
          _int(r.get("tz_offset")), _json(r.get("raw")))
         for r in rows))


def insert_events(user: str, rows: Iterable[dict]) -> int:
    """Importer: source, tst, type, optional device, raw. Idempotent ueber
    den Index (source, device, tst, type, raw) — dieselbe Nachricht zweimal
    eingelesen bleibt eine Zeile."""
    now = time.time()
    return _bulk(user,
        """INSERT OR IGNORE INTO events(source, device, tst, type, raw, received)
           VALUES (?,?,?,?,?,?)""",
        ((r["source"], r.get("device") or "", int(r["tst"]), r["type"],
          _json(r.get("raw")), now)
         for r in rows))


def insert_places(user: str, rows: Iterable[dict]) -> int:
    """Importer: source, ext_id, optional name, lat, lon, city, country, geo,
    raw. Idempotent über (source, ext_id)."""
    return _bulk(user,
        """INSERT OR IGNORE INTO places
           (source, ext_id, name, lat, lon, city, country, geo, raw)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        ((r["source"], str(r["ext_id"]), r.get("name"), _num(r.get("lat")),
          _num(r.get("lon")), r.get("city"), r.get("country"),
          _json(r["geo"]) if r.get("geo") is not None else None, _json(r.get("raw")))
         for r in rows))


def delete_source(user: str, source_prefix: str) -> Dict[str, int]:
    """Importer-Neulauf: alle Zeilen einer Quelle (Präfix-Match, z. B.
    'google' trifft auch 'google:h1') aus points/visits/activities/
    segments/places entfernen. Betroffene Monate werden für den Export
    als geändert markiert. Rückgabe: gelöschte Zeilen je Tabelle."""
    if not has_store(user):
        return {}
    c = _conn(user)
    like = source_prefix + "%"
    out: Dict[str, int] = {}
    with _lock(user):
        c.execute("BEGIN")
        try:
            months = c.execute(
                "SELECT DISTINCT strftime('%Y-%m', tst, 'unixepoch') m FROM points WHERE source LIKE ?",
                (like,)).fetchall()
            for r in months:
                _mark_dirty(c, r["m"])
            for table in ("points", "visits", "activities", "segments", "places"):
                out[table] = c.execute(f"DELETE FROM {table} WHERE source LIKE ?", (like,)).rowcount
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    return out


def get_meta(user: str, key: str) -> Optional[str]:
    if not has_store(user):
        return None
    c = _conn(user)
    with _lock(user):
        r = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else None


def set_meta(user: str, key: str, value: str) -> None:
    c = _conn(user)
    with _lock(user):
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))


def get_place(user: str, source: str, ext_id: str) -> Optional[dict]:
    if not has_store(user):
        return None
    c = _conn(user)
    with _lock(user):
        r = c.execute("SELECT name, lat, lon, city, country, geo FROM places "
                      "WHERE source = ? AND ext_id = ?", (source, ext_id)).fetchone()
    return dict(r) if r else None


def delete_derived(user: str, source: str, ts_from: int, ts_to: int) -> Dict[str, int]:
    """Ableitungen einer Quelle mit Start im Fenster entfernen (Neuberechnung)."""
    if not has_store(user):
        return {}
    mark_months_dirty(user, ts_from, ts_to)   # vor dem Löschen: Monate erfassen
    c = _conn(user)
    out = {}
    with _lock(user):
        for table in ("visits", "activities"):
            out[table] = c.execute(
                f"DELETE FROM {table} WHERE source = ? AND start_ts >= ? AND start_ts < ?",
                (source, int(ts_from), int(ts_to))).rowcount
    return out


def _span(slot: dict, a, b) -> None:
    if a is not None and (slot["first_ts"] is None or a < slot["first_ts"]):
        slot["first_ts"] = int(a)
    if b is not None and (slot["last_ts"] is None or b > slot["last_ts"]):
        slot["last_ts"] = int(b)


def source_stats(user: str) -> List[dict]:
    """Je Quelle: Zeilen pro Tabelle und abgedeckte Zeitspanne. Grundlage
    fuer die Quellenverwaltung — einen Import rueckgaengig machen oder nach
    einem Umstieg die Altquelle im Ueberlappungszeitraum entfernen."""
    if not has_store(user):
        return []
    c = _conn(user)
    out: Dict[str, dict] = {}

    def slot(src: str) -> dict:
        return out.setdefault(src, {"source": src, "points": 0, "visits": 0,
                                    "activities": 0, "segments": 0, "places": 0,
                                    "first_ts": None, "last_ts": None})

    with _lock(user):
        for r in c.execute("SELECT source, COUNT(*) n, MIN(tst) a, MAX(tst) b "
                           "FROM points GROUP BY source"):
            sl = slot(r["source"]); sl["points"] = r["n"]; _span(sl, r["a"], r["b"])
        for table in ("visits", "activities"):
            for r in c.execute(f"SELECT source, COUNT(*) n, MIN(start_ts) a, MAX(end_ts) b "
                               f"FROM {table} GROUP BY source"):
                sl = slot(r["source"]); sl[table] = r["n"]; _span(sl, r["a"], r["b"])
        for table in ("segments", "places"):
            for r in c.execute(f"SELECT source, COUNT(*) n FROM {table} GROUP BY source"):
                slot(r["source"])[table] = r["n"]
    return sorted(out.values(), key=lambda sl: (sl["first_ts"] or 0, sl["source"]))


def first_derivable_ts(user: str, sources) -> Optional[int]:
    if not has_store(user):
        return None
    c = _conn(user)
    marks = ",".join("?" for _ in sources)
    with _lock(user):
        r = c.execute(f"SELECT MIN(tst) t FROM points WHERE source IN ({marks}) OR source LIKE 'gpx:%'",
                      tuple(sources)).fetchone()
    return int(r["t"]) if r and r["t"] is not None else None


def last_foreign_visit_end(user: str) -> Optional[int]:
    """Ende der letzten nicht selbst abgeleiteten Besuche **und Wege**
    (Dawarich/Google). Beides zählt: Dawarich hat am Umstiegstag noch
    Wege bis kurz vor dem Stopp geliefert, aber keinen Besuch mehr —
    ohne die Wege würde die eigene Ableitung denselben Tag noch einmal
    rechnen und die Tagesansicht zeigte beide Sätze nebeneinander."""
    if not has_store(user):
        return None
    c = _conn(user)
    with _lock(user):
        r = c.execute(
            "SELECT MAX(t) t FROM ("
            "  SELECT MAX(end_ts) t FROM visits WHERE source != 'mpd'"
            "  UNION ALL SELECT MAX(end_ts) FROM activities WHERE source != 'mpd')"
        ).fetchone()
    return int(r["t"]) if r and r["t"] is not None else None


# ---------------------------------------------------------------------------
# Abfragen
# ---------------------------------------------------------------------------

_VISIT_COLS = ("source", "start_ts", "end_ts", "tz_offset", "lat", "lon",
               "place_ref", "place_name", "semantic", "probability")
_ACTIVITY_COLS = ("source", "start_ts", "end_ts", "tz_offset", "start_lat",
                  "start_lon", "end_lat", "end_lon", "distance_m", "type",
                  "probability")
# custom_name gehoert dazu (14.09.2026): Rohpunkte sind Messwerte, Besuche und
# Wege ein Rechenergebnis — ein selbst vergebener Ortsname ist eine menschliche
# Entscheidung und aus nichts wiederherstellbar. Ohne ihn log das Archiv, das
# im Kopf von /api/trails/archive "wer das hier herunterlaedt, hat alles"
# verspricht.
_PLACE_COLS = ("source", "ext_id", "name", "custom_name",
               "lat", "lon", "city", "country", "geo")

# Archiv-Spalten der Rohtabellen (15.09.2026). Bis dahin stand in der
# Monatsdatei je Rohzeile nur die Originalnachricht plus Zuordnung —
# Breite und Laenge waren keine Felder, sie entstanden erst beim Einlesen
# aus der Originalnachricht. Diese Umrechnung gibt es aber nur fuer
# OwnTracks; Punkte aus Google oder Dawarich waeren aus dem Archiv nicht
# zurueckzuholen gewesen. Ein Archiv, aus dem die Haelfte nicht
# zurueckkommt, ist keines. Jetzt tragen Rohzeilen ihre Spalten genauso
# wie Besuche und Orte. `id` gehoert NICHT dazu — eine Zeilennummer gilt
# nur in der Datenbank, aus der sie stammt.
_ARCH_POINT_COLS = ("source", "device", "tst", "tz_offset", "lat", "lon", "alt",
                    "acc", "vacc", "vel", "cog", "batt", "bs", "conn", "trigger",
                    "motion", "country", "city", "geo")
_ARCH_EVENT_COLS = ("source", "device", "tst", "type")
# Ohne "kind": die Tabelle hat selbst eine Spalte dieses Namens, die
# sonst die Archiv-Kennung ueberschriebe. Sie steckt wie bisher in
# der Kennung selbst ("segment:<kind>").
_ARCH_SEG_COLS = ("source", "start_ts", "end_ts", "tz_offset")

_POINT_COLS = ("id", "source", "device", "tst", "tz_offset", "lat", "lon", "alt",
               "acc", "vacc", "vel", "cog", "batt", "conn", "trigger", "motion",
               "country", "city")


def _point_dict(r: sqlite3.Row, with_raw: bool = False) -> dict:
    d = {k: r[k] for k in _POINT_COLS}
    if with_raw:
        try:
            d["raw"] = json.loads(r["raw"])
        except Exception:
            d["raw"] = None
    return d


def count_points(user: str, ts_from: int, ts_to: int) -> int:
    if not has_store(user):
        return 0
    c = _conn(user)
    with _lock(user):
        return c.execute("SELECT COUNT(*) n FROM points WHERE tst >= ? AND tst < ?",
                         (int(ts_from), int(ts_to))).fetchone()["n"]


def iter_points(user: str, ts_from: int, ts_to: int, *, chunk: int = 5000,
                source: Optional[str] = None):
    """Punkte im Zeitraum als Strom, aufsteigend nach (tst, id) — für den
    Export beliebig großer Zeiträume. Liest in Blöcken und gibt die Sperre
    zwischen den Blöcken frei, damit der Ingest nicht wartet."""
    if not has_store(user):
        return
    c = _conn(user)
    sql = ("SELECT * FROM points WHERE tst >= ? AND tst < ? AND (tst, id) > (?, ?)"
           + (" AND source = ?" if source else "")
           + " ORDER BY tst, id LIMIT ?")
    last_tst, last_id = int(ts_from) - 1, 0
    while True:
        args = [int(ts_from), int(ts_to), last_tst, last_id]
        if source:
            args.append(source)
        args.append(int(chunk))
        with _lock(user):
            rows = c.execute(sql, args).fetchall()
        if not rows:
            return
        for r in rows:
            yield _point_dict(r)
        last_tst, last_id = rows[-1]["tst"], rows[-1]["id"]
        if len(rows) < chunk:
            return


def query_points(user: str, ts_from: int, ts_to: int, *,
                 bbox: Optional[tuple] = None, source: Optional[str] = None,
                 limit: int = 20000, thin: Optional[int] = None,
                 with_raw: bool = False) -> dict:
    """Punkte im Zeitraum [ts_from, ts_to), aufsteigend nach Zeit.
    bbox = (min_lat, min_lon, max_lat, max_lon). thin = Zielanzahl:
    liegen mehr Punkte vor, wird gleichmäßig ausgedünnt (jeder k-te),
    Anfang und Ende bleiben. limit deckelt hart (nach dem Ausdünnen)."""
    if not has_store(user):
        return {"points": [], "total": 0, "thinned": False}
    c = _conn(user)
    sql = "SELECT * FROM points WHERE tst >= ? AND tst < ?"
    args: list = [int(ts_from), int(ts_to)]
    if bbox:
        sql += " AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?"
        args += [bbox[0], bbox[2], bbox[1], bbox[3]]
    if source:
        sql += " AND source = ?"
        args.append(source)
    sql += " ORDER BY tst, id"
    with _lock(user):
        rows = c.execute(sql, args).fetchall()
    total = len(rows)
    thinned = False
    if thin and total > thin > 1:
        step = total / (thin - 1)
        idx = sorted({min(total - 1, int(round(i * step))) for i in range(thin)})
        rows = [rows[i] for i in idx]
        thinned = True
    if len(rows) > limit:
        rows = rows[:limit]
        thinned = True
    return {"points": [_point_dict(r, with_raw) for r in rows],
            "total": total, "thinned": thinned}


# Spalten fuer die API-Ausgabe — mit `id`, weil die Oberflaeche einen
# Schluessel je Zeile braucht. Hiessen bis zum 15.09.2026 _VISIT_COLS und
# ueberschrieben damit still die gleichnamige Archiv-Liste weiter oben:
# Besuche landeten mitsamt ihrer internen Zeilennummer im Archiv, Wege
# nicht. Eine Zeilennummer ist beim Zurueckspielen in eine andere
# Datenbank wertlos und irrefuehrend.
_VISIT_API_COLS = ("id", "source", "start_ts", "end_ts", "tz_offset", "lat", "lon",
                   "place_ref", "place_name", "semantic", "probability")
_ACT_API_COLS = ("id", "source", "start_ts", "end_ts", "tz_offset", "start_lat", "start_lon",
                 "end_lat", "end_lon", "distance_m", "type", "probability")


def _rows(user: str, sql: str, args: tuple, cols: tuple, with_raw: bool) -> List[dict]:
    if not has_store(user):
        return []
    c = _conn(user)
    with _lock(user):
        rows = c.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = {k: r[k] for k in cols}
        if with_raw:
            try:
                d["raw"] = json.loads(r["raw"])
            except Exception:
                d["raw"] = None
        out.append(d)
    return out


def query_visits(user: str, ts_from: int, ts_to: int, *, with_raw: bool = False,
                 limit: int = 5000) -> List[dict]:
    """Besuche, die den Zeitraum berühren. Ortsname: eigener Eintrag, sonst
    über places (source, ext_id = place_ref) — Dawarichs Geocoder-Namen."""
    rows = _rows(user,
        """SELECT v.*, COALESCE(p.custom_name, v.place_name, p.name) AS place_name_res,
                  (p.custom_name IS NOT NULL) AS place_custom,
                  p.city AS place_city, p.country AS place_country
           FROM visits v
           LEFT JOIN places p ON p.source = v.source AND p.ext_id = v.place_ref
           WHERE v.end_ts > ? AND v.start_ts < ?
           ORDER BY v.start_ts LIMIT ?""",
        (int(ts_from), int(ts_to), int(limit)),
        _VISIT_API_COLS + ("place_name_res", "place_custom", "place_city", "place_country"), with_raw)
    for d in rows:
        d["place_name"] = d.pop("place_name_res")
        d["custom"] = bool(d.pop("place_custom"))     # eigener Name gesetzt
        d["city"] = d.pop("place_city")
        d["country"] = d.pop("place_country")
    return rows


def set_place_name(user: str, source: str, place_ref: str, name: Optional[str]) -> dict:
    """Eigenen Namen fuer einen Ort setzen (None/leer = zuruecknehmen).

    Der Ort ist (source, place_ref) — dieselbe Kennung, ueber die Besuche
    und places verknuepft sind; der Name gilt damit fuer alle Besuche dort,
    auch kuenftige. Gibt es noch keine places-Zeile (mpd-Besuche tragen
    ihren Namen inline), wird sie angelegt, Koordinaten aus den Besuchen.
    """
    if not has_store(user):
        raise KeyError(user)
    name = (name or "").strip() or None
    c = _conn(user)
    with _lock(user):
        row = c.execute("SELECT id FROM places WHERE source=? AND ext_id=?",
                        (source, str(place_ref))).fetchone()
        if row is None:
            agg = c.execute("""SELECT AVG(lat) AS lat, AVG(lon) AS lon, COUNT(*) AS n
                               FROM visits WHERE source=? AND place_ref=?""",
                            (source, str(place_ref))).fetchone()
            if not agg or not agg["n"]:
                raise LookupError(f"{source}/{place_ref}")
            c.execute("""INSERT INTO places(source, ext_id, name, lat, lon, raw)
                         VALUES (?,?,NULL,?,?,'{}')""",
                      (source, str(place_ref), agg["lat"], agg["lon"]))
        c.execute("UPDATE places SET custom_name=? WHERE source=? AND ext_id=?",
                  (name, source, str(place_ref)))
        c.commit()
        p = c.execute("SELECT name, custom_name, lat, lon FROM places WHERE source=? AND ext_id=?",
                      (source, str(place_ref))).fetchone()
    return {"source": source, "place_ref": str(place_ref),
            "name": p["custom_name"] or p["name"], "custom": p["custom_name"] is not None,
            "osm_name": p["name"], "lat": p["lat"], "lon": p["lon"]}


def query_activities(user: str, ts_from: int, ts_to: int, *, with_raw: bool = False,
                     limit: int = 5000) -> List[dict]:
    return _rows(user,
        """SELECT * FROM activities WHERE end_ts > ? AND start_ts < ?
           ORDER BY start_ts LIMIT ?""",
        (int(ts_from), int(ts_to), int(limit)), _ACT_API_COLS, with_raw)


def unnamed_places(user: str, *, limit: int = 500) -> List[dict]:
    """Orte ohne Namen, **nach verbrachter Zeit sortiert**.

    Ein Besuch gilt als benannt, wenn er selbst einen Namen trägt oder
    eine Ortszeile zu seinem Verweis existiert. Google-Besuche tragen nur
    eine Kennung und treffen ins Leere — das sind die hier.

    Gruppiert wird über (source, place_ref), nicht je Besuch: dieselbe
    Kennung meint über elf Jahre denselben Laden. Die Sortierung nach
    Aufenthaltsdauer ist der eigentliche Trick — bei einem gedrosselten
    Dienst entscheidet sie, dass die erste Nacht Zuhause, Arbeit und die
    Stammorte benennt und nicht dreihundert Einmal-Stopps."""
    if not has_store(user):
        return []
    c = _conn(user)
    with _lock(user):
        rows = c.execute(
            """SELECT v.source, v.place_ref, COUNT(*) AS n,
                      SUM(MAX(v.end_ts - v.start_ts, 0)) AS seconds,
                      AVG(v.lat) AS lat, AVG(v.lon) AS lon,
                      MIN(v.start_ts) AS first_ts, MAX(v.start_ts) AS last_ts
               FROM visits v
               LEFT JOIN places p ON p.source = v.source AND p.ext_id = v.place_ref
               WHERE v.place_ref IS NOT NULL AND v.place_name IS NULL
                 AND p.id IS NULL AND v.lat IS NOT NULL
               GROUP BY v.source, v.place_ref
               ORDER BY seconds DESC, n DESC
               LIMIT ?""", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def top_places(user: str, *, limit: int = 50, ts_from: Optional[int] = None,
               ts_to: Optional[int] = None) -> List[dict]:
    """„Wie oft war ich hier": Besuche je Ort (place_ref je Quelle), mit
    Name/Stadt/Land aus places, sortiert nach Anzahl."""
    if not has_store(user):
        return []
    c = _conn(user)
    sql = """SELECT v.source, v.place_ref, COUNT(*) AS n,
                    SUM(v.end_ts - v.start_ts) AS seconds,
                    MIN(v.start_ts) AS first_ts, MAX(v.start_ts) AS last_ts,
                    COALESCE(p.custom_name, p.name, MAX(v.place_name)) AS name,
                    (p.custom_name IS NOT NULL) AS custom,
                    COALESCE(p.lat, AVG(v.lat)) AS lat, COALESCE(p.lon, AVG(v.lon)) AS lon,
                    p.city, p.country
             FROM visits v
             LEFT JOIN places p ON p.source = v.source AND p.ext_id = v.place_ref
             WHERE v.place_ref IS NOT NULL"""
    args: list = []
    if ts_from is not None and ts_to is not None:
        sql += " AND v.end_ts > ? AND v.start_ts < ?"
        args += [int(ts_from), int(ts_to)]
    sql += " GROUP BY v.source, v.place_ref ORDER BY n DESC, seconds DESC LIMIT ?"
    args.append(int(limit))
    with _lock(user):
        rows = c.execute(sql, args).fetchall()
    out = [{k: r[k] for k in ("source", "place_ref", "n", "seconds", "first_ts", "last_ts",
                              "name", "custom", "lat", "lon", "city", "country")} for r in rows]
    for d in out:
        d["custom"] = bool(d["custom"])
    return out


def heatmap(user: str, ts_from: int, ts_to: int, *, cell: float = 0.01,
            bbox: Optional[tuple] = None, limit: int = 20000) -> dict:
    """Rasterzählung: Punkte je Zelle (cell in Grad, 0.01 ≈ 1 km). Liefert
    Zellmittelpunkte + Zähler, nach Zähler absteigend, gedeckelt."""
    if not has_store(user):
        return {"cell": cell, "cells": [], "total": 0}
    c = _conn(user)
    sql = """SELECT CAST(FLOOR(lat / ?) AS INTEGER) AS gy, CAST(FLOOR(lon / ?) AS INTEGER) AS gx,
                    COUNT(*) AS n
             FROM points WHERE tst >= ? AND tst < ?"""
    args: list = [cell, cell, int(ts_from), int(ts_to)]
    if bbox:
        sql += " AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?"
        args += [bbox[0], bbox[2], bbox[1], bbox[3]]
    sql += " GROUP BY gy, gx ORDER BY n DESC LIMIT ?"
    args.append(int(limit) + 1)
    with _lock(user):
        rows = c.execute(sql, args).fetchall()
    truncated = len(rows) > limit
    rows = rows[:limit]
    return {"cell": cell, "truncated": truncated, "total": sum(r["n"] for r in rows),
            "cells": [[round((r["gy"] + 0.5) * cell, 6), round((r["gx"] + 0.5) * cell, 6), r["n"]]
                      for r in rows]}


def day_counts(user: str, ts_from: int, ts_to: int, tz_offset_min: int = 0) -> Dict[str, int]:
    """Punkte je Kalendertag (Lokalzeit per tz_offset_min) im Zeitraum —
    Futter für den Kalender des Clients."""
    if not has_store(user):
        return {}
    c = _conn(user)
    with _lock(user):
        rows = c.execute(
            """SELECT date(tst + ?, 'unixepoch') AS d, COUNT(*) AS n
               FROM points WHERE tst >= ? AND tst < ? GROUP BY d ORDER BY d""",
            (int(tz_offset_min) * 60, int(ts_from), int(ts_to))).fetchall()
    return {r["d"]: r["n"] for r in rows}


def status(user: str) -> dict:
    if not has_store(user):
        return {"exists": False, "points": 0, "events": 0, "visits": 0,
                "activities": 0, "segments": 0, "first_tst": None, "last_tst": None,
                "sources": {}, "devices": []}
    c = _conn(user)
    with _lock(user):
        agg = c.execute("SELECT COUNT(*) n, MIN(tst) a, MAX(tst) b FROM points").fetchone()
        ev = c.execute("SELECT COUNT(*) n FROM events").fetchone()["n"]
        vi = c.execute("SELECT COUNT(*) n FROM visits").fetchone()["n"]
        sg = c.execute("SELECT COUNT(*) n FROM segments").fetchone()["n"]
        ac = c.execute("SELECT COUNT(*) n FROM activities").fetchone()["n"]
        src = c.execute("SELECT source, COUNT(*) n FROM points GROUP BY source").fetchall()
        devs = c.execute("SELECT * FROM devices ORDER BY created").fetchall()
    return {
        "exists": True,
        "points": agg["n"], "events": ev, "visits": vi, "activities": ac, "segments": sg,
        "first_tst": agg["a"], "last_tst": agg["b"],
        "sources": {r["source"]: r["n"] for r in src},
        "devices": [_device_dict(r) for r in devs],
    }


# ---------------------------------------------------------------------------
# Geräte + Ingest-Token
# ---------------------------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _device_dict(r: sqlite3.Row) -> dict:
    return {"device_id": r["device_id"], "name": r["name"],
            "has_token": r["token_hash"] is not None,
            "created": r["created"], "last_seen": r["last_seen"],
            "last_tst": r["last_tst"]}


def create_device(user: str, device_id: str, name: Optional[str]) -> str:
    """Gerät anlegen (oder Token erneuern) und den Klartext-Token
    zurückgeben — der einzige Moment, in dem er sichtbar ist."""
    token = secrets.token_urlsafe(24)
    c = _conn(user)
    now = time.time()
    with _lock(user):
        c.execute(
            """INSERT INTO devices(device_id, name, token_hash, created)
               VALUES(?,?,?,?)
               ON CONFLICT(device_id) DO UPDATE SET
                 name = COALESCE(excluded.name, devices.name),
                 token_hash = excluded.token_hash""",
            (device_id, name, _hash_token(token), now))
    return token


def list_devices(user: str) -> List[dict]:
    if not has_store(user):
        return []
    c = _conn(user)
    with _lock(user):
        rows = c.execute("SELECT * FROM devices ORDER BY created").fetchall()
    return [_device_dict(r) for r in rows]


def delete_device(user: str, device_id: str) -> bool:
    """Gerät samt Token entfernen. Die Punkte des Geräts bleiben."""
    if not has_store(user):
        return False
    c = _conn(user)
    with _lock(user):
        cur = c.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
    return cur.rowcount > 0


def verify_device_token(user: str, token: str) -> Optional[str]:
    """Token gegen alle Geräte des Nutzers prüfen → device_id oder None.
    Konstantzeit-Vergleich je Zeile; die Geräteliste ist winzig."""
    if not token or not has_store(user):
        return None
    h = _hash_token(token)
    c = _conn(user)
    with _lock(user):
        rows = c.execute(
            "SELECT device_id, token_hash FROM devices WHERE token_hash IS NOT NULL").fetchall()
    for r in rows:
        if secrets.compare_digest(r["token_hash"], h):
            return r["device_id"]
    return None


# ---------------------------------------------------------------------------
# Export (Dateien bleiben die Wahrheit)
# ---------------------------------------------------------------------------

def mark_months_dirty(user: str, ts_from: int, ts_to: int) -> None:
    """Monate im Fenster für den nächsten Export vormerken. Nötig, wenn sich
    abgeleitete Zeilen ändern (Erkennung, Löschen) — Rohpunkte markieren
    sich beim Einfügen selbst."""
    if not has_store(user):
        return
    c = _conn(user)
    with _lock(user):
        for r in c.execute(
                "SELECT DISTINCT strftime('%Y-%m', ts, 'unixepoch') m FROM "
                "(SELECT ? AS ts UNION SELECT ?)", (int(ts_from), int(ts_to) - 1)):
            _mark_dirty(c, r["m"])
        # dazwischenliegende Monate mit abgeleiteten Zeilen
        for table in ("visits", "activities"):
            for r in c.execute(
                    f"SELECT DISTINCT strftime('%Y-%m', start_ts, 'unixepoch') m "
                    f"FROM {table} WHERE start_ts >= ? AND start_ts < ?",
                    (int(ts_from), int(ts_to))):
                _mark_dirty(c, r["m"])


def _write_jsonl(path: Path, lines: Iterable[dict]) -> int:
    """Atomar schreiben (tmp + rename), Rechte 0600. Rückgabe: Zeilen.

    Endet der Name auf `.gz`, wird gepackt geschrieben (14.09.2026).
    Zeilen-JSON aus Standortpunkten komprimiert sich um etwa Faktor 8 —
    in der Ursprungsinstallation 318 MB Archiv statt rund 40. Geschrieben wird einmal im
    Monat, gelesen fast nie; und an der Zusage, die Dateien seien „auch
    in zehn Jahren lesbar", ändert gzip nichts."""
    tmp = path.with_name(path.name + ".tmp")
    n = 0
    opener = (partial(gzip.open, tmp, "wt", encoding="utf-8", compresslevel=6)
              if path.name.endswith(".gz")
              else partial(open, tmp, "w", encoding="utf-8"))
    with opener() as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
            n += 1
    os.replace(tmp, path)
    # Ungepackten Vorgaenger ablegen, sonst laege derselbe Monat zweimal da.
    if path.name.endswith(".gz"):
        path.with_name(path.name[:-3]).unlink(missing_ok=True)
    try:
        path.chmod(0o600)
    except Exception:
        pass
    return n


def _archive_row(kind: str, r: sqlite3.Row, cols) -> dict:
    line = {"kind": kind}
    for col in cols:
        v = r[col]
        if v is not None:
            line[col] = v
    try:
        line["raw"] = json.loads(r["raw"])
    except Exception:
        line["raw"] = {}
    return line


def compress_legacy_exports(user: str) -> int:
    """Ungepackte Monatsdateien aus der Zeit vor dem 14.09.2026 nachtraeglich
    packen. Der Export schreibt nur geaenderte Monate neu — ohne diesen Lauf
    blieben alte Monate fuer immer ungepackt, in der Ursprungsinstallation 126
    Dateien aus zwoelf Jahren. Einmalig; danach findet der Glob nichts mehr.

    Gepackt wird ueber eine Nebendatei und Umbenennen, das Original faellt
    erst danach weg — ein Abbruch laesst also nie eine Luecke."""
    d = export_dir(user)
    if not d.is_dir():
        return 0
    n = 0
    for f in sorted(d.glob("*.jsonl")):
        ziel = f.with_name(f.name + ".gz")
        if ziel.exists():
            f.unlink(missing_ok=True)      # Rest eines abgebrochenen Laufs
            continue
        tmp = ziel.with_name(ziel.name + ".tmp")
        try:
            with open(f, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, length=1 << 20)
            os.replace(tmp, ziel)
            ziel.chmod(0o600)
            f.unlink()
            n += 1
        except OSError as e:
            tmp.unlink(missing_ok=True)
            logger.warning("Archiv packen fehlgeschlagen (%s): %s", f.name, e)
    if n:
        logger.info("Trails Archiv %s: %d Altdateien gepackt", user, n)
    return n


def list_export_files(user: str) -> List[dict]:
    """Das Archiv auf der Platte: je Datei Name, Art, Monat, Größe, Stand.
    Grundlage für die Mitnahme — was hier liegt, ist vollständig."""
    d = export_dir(user)
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.iterdir()):
        if f.name.endswith(".tmp"):
            continue
        # Seit 14.09.2026 gepackt; ungepackte Altbestaende bleiben lesbar.
        stamm = f.name[:-3] if f.name.endswith(".gz") else f.name
        if not stamm.endswith(".jsonl"):
            continue
        st = f.stat()
        if stamm == "places.jsonl":
            kind, month = "places", None
        elif stamm.endswith(".derived.jsonl"):
            kind, month = "derived", stamm[:-len(".derived.jsonl")]
        else:
            kind, month = "raw", stamm[:-len(".jsonl")]
        out.append({"name": f.name, "kind": kind, "month": month,
                    "bytes": st.st_size, "mtime": int(st.st_mtime)})
    return out


def create_snapshot(user: str) -> Optional[dict]:
    """Konsistente Kopie der Datenbank, im laufenden Betrieb.

    `VACUUM INTO` erzeugt eine in sich stimmige, aufgeräumte Kopie —
    anders als ein Dateikopieren, das das Begleitprotokoll (WAL) nicht
    mitnimmt und mitten in einem Schreibvorgang treffen kann. Zuerst in
    eine Nebendatei, dann umbenennen: ein Abbruch hinterlässt keinen
    halben Wiederherstellungspunkt."""
    if not has_store(user):
        return None
    d = snapshot_dir(user)
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    path = d / f"{_safe_name(user)}-{stamp}.sqlite"
    tmp = path.with_name(path.name + ".tmp")
    c = _conn(user)
    with _lock(user):
        if tmp.exists():
            tmp.unlink()
        c.execute("VACUUM INTO ?", (str(tmp),))
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except Exception:
        pass
    st = path.stat()
    logger.info("Trails Sicherungspunkt %s: %s (%.1f MB)", user, path.name,
                st.st_size / 1e6)
    return {"name": path.name, "bytes": st.st_size, "created": int(st.st_mtime)}


def list_snapshots(user: str) -> List[dict]:
    d = snapshot_dir(user)
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.iterdir(), reverse=True):
        if not f.name.endswith(".sqlite"):
            continue
        st = f.stat()
        out.append({"name": f.name, "bytes": st.st_size, "created": int(st.st_mtime)})
    return out


def delete_snapshot(user: str, name: str) -> bool:
    path = snapshot_dir(user) / name
    if not path.is_file():
        return False
    path.unlink()
    logger.info("Trails Sicherungspunkt geloescht %s: %s", user, name)
    return True


def all_months(user: str) -> List[str]:
    """Jeder Monat, in dem irgendetwas liegt — für einen vollständigen
    Neuaufbau des Archivs. Die Vormerkung („dirty") kennt nur Änderungen
    seit ihrer Einführung; Altbestand aus einem Import taucht dort nie auf."""
    if not has_store(user):
        return []
    c = _conn(user)
    out = set()
    with _lock(user):
        for table, col in (("points", "tst"), ("events", "tst"), ("visits", "start_ts"),
                           ("activities", "start_ts"), ("segments", "start_ts")):
            for r in c.execute(f"SELECT DISTINCT strftime('%Y-%m', {col}, 'unixepoch') m "
                               f"FROM {table}"):
                if r["m"]:
                    out.add(r["m"])
    return sorted(out)


def export_months(user: str, months: Optional[Iterable[str]] = None) -> List[str]:
    """Schreibt je Monat eine Datei export/<user>/YYYY-MM.jsonl.gz mit einer
    Zeile pro Punkt/Ereignis: {"kind":"point"|"event","source","device",
    "tst","raw":{…}} — die Rohnachricht unverändert, dazu die Zuordnung.
    Ohne `months`: alle als geändert markierten Monate. Atomar (tmp+rename).
    Rückgabe: geschriebene Monate."""
    if not has_store(user):
        return []
    c = _conn(user)
    with _lock(user):
        if months is None:
            months = [r["key"][6:] for r in
                      c.execute("SELECT key FROM meta WHERE key LIKE 'dirty:%'").fetchall()]
        months = sorted(set(months))
        if not months:
            return []
        out_dir = export_dir(user)
        out_dir.mkdir(parents=True, exist_ok=True)
        # Einmalig: ungepackte Monatsdateien aus der Zeit vor dem 14.09.2026.
        # Danach findet der Glob nichts mehr und der Aufruf kostet nichts.
        compress_legacy_exports(user)
        done = []
        for m in months:
            try:
                start = datetime.strptime(m, "%Y-%m").replace(tzinfo=timezone.utc)
            except ValueError:
                c.execute("DELETE FROM meta WHERE key = ?", (f"dirty:{m}",))
                continue
            nxt = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
            a, b = int(start.timestamp()), int(nxt.timestamp())
            # Fenster ist der exakte UTC-Monat: jede Zeile steht in genau
            # einer Datei. Ein überlappendes Fenster würde Punkte an den
            # Monatsgrenzen doppeln — für ein Archiv schlechter als eine
            # Zeile, die im Nachbarmonat der Ortszeit liegt.
            def _raw_lines():
                # Drei getrennte Abfragen statt eines UNION: Die Tabellen
                # haben verschiedene Spalten, und genau die sollen mit.
                for r in c.execute("SELECT * FROM points WHERE tst >= ? AND tst < ? "
                                   "ORDER BY tst", (a, b)):
                    yield _archive_row("point", r, _ARCH_POINT_COLS)
                for r in c.execute("SELECT * FROM events WHERE tst >= ? AND tst < ? "
                                   "ORDER BY tst", (a, b)):
                    yield _archive_row("event", r, _ARCH_EVENT_COLS)
                for r in c.execute("SELECT * FROM segments WHERE start_ts >= ? AND start_ts < ? "
                                   "ORDER BY start_ts", (a, b)):
                    yield _archive_row("segment:" + r["kind"], r, _ARCH_SEG_COLS)

            def _derived_lines():
                for r in c.execute("SELECT * FROM visits WHERE start_ts >= ? AND start_ts < ? "
                                   "ORDER BY start_ts", (a, b)):
                    yield _archive_row("visit", r, _VISIT_COLS)
                for r in c.execute("SELECT * FROM activities WHERE start_ts >= ? AND start_ts < ? "
                                   "ORDER BY start_ts", (a, b)):
                    yield _archive_row("activity", r, _ACTIVITY_COLS)

            n = _write_jsonl(out_dir / f"{m}.jsonl.gz", _raw_lines())
            # Abgeleitetes je Monat in eigener Datei — leere Monate erzeugen
            # keine Karteileiche.
            dpath = out_dir / f"{m}.derived.jsonl.gz"
            nd = _write_jsonl(dpath, _derived_lines())
            if nd == 0:
                dpath.unlink(missing_ok=True)
            c.execute("DELETE FROM meta WHERE key = ?", (f"dirty:{m}",))
            done.append(m)
            logger.info("Trails export %s/%s: %d Zeilen, %d abgeleitet", user, m, n, nd)

        if done:
            # Orte sind nicht monatsgebunden (Nachschlagewerk für place_ref)
            ppath = out_dir / "places.jsonl.gz"
            np = _write_jsonl(ppath, (
                _archive_row("place", r, _PLACE_COLS)
                for r in c.execute("SELECT * FROM places ORDER BY source, ext_id")))
            if np == 0:
                ppath.unlink(missing_ok=True)
        return done


def _read_jsonl(path: Path) -> Iterable[dict]:
    """Zeilen-JSON lesen, gepackt oder nicht — am Namen erkannt. Kaputte
    Zeilen werden uebersprungen und gezaehlt, nicht geworfen: Ein Archiv
    mit einer beschaedigten Zeile soll die restlichen 300.000 hergeben."""
    opener = (partial(gzip.open, path, "rt", encoding="utf-8")
              if path.name.endswith(".gz")
              else partial(open, path, "r", encoding="utf-8"))
    with opener() as f:
        for zeile in f:
            zeile = zeile.strip()
            if not zeile:
                continue
            try:
                yield json.loads(zeile)
            except Exception:
                logger.warning("Trails import %s: unlesbare Zeile uebersprungen", path.name)


def _punkt_aus_zeile(line: dict) -> Optional[dict]:
    """Eine Archivzeile in eine Punktzeile fuer insert_points() uebersetzen.

    Zwei Formate, weil es zwei Zeitalter gibt:

    * **Seit 15.09.2026** tragen Rohzeilen ihre Spalten selbst — lat/lon
      stehen als Felder da, unabhaengig davon, aus welcher Quelle sie
      stammen. Das ist der Normalfall.
    * **Aeltere Dateien** enthalten nur die Originalnachricht. Dann wird
      versucht, Breite und Laenge daraus zu lesen. Das gelingt bei
      OwnTracks-Nachrichten (`lat`/`lon`) und bei allem, was dieselben
      Feldnamen benutzt. Gelingt es nicht, wird die Zeile uebergangen —
      lieber eine Luecke als ein Punkt auf Null Grad Nord.
    """
    if line.get("lat") is not None and line.get("lon") is not None:
        return line
    roh = line.get("raw") or {}
    if not isinstance(roh, dict):
        return None
    lat, lon = roh.get("lat"), roh.get("lon")
    if lat is None or lon is None:
        return None
    erg = {k: v for k, v in line.items() if k != "kind"}
    erg["lat"], erg["lon"] = lat, lon
    for feld in ("alt", "acc", "vacc", "vel", "cog", "batt", "bs",
                 "conn", "trigger", "motion"):
        if erg.get(feld) is None and roh.get(feld) is not None:
            erg[feld] = roh[feld]
    return erg


def import_months(user: str, months: Optional[Iterable[str]] = None) -> Dict[str, int]:
    """Das Gegenstueck zu export_months(): Monatsdateien wieder einlesen.

    Der Kopf dieses Moduls verspricht seit jeher „der Store ist daraus
    jederzeit neu aufbaubar". Geschrieben wurde dafuer nur die eine
    Richtung; bis zum 15.09.2026 gab es ueberhaupt keinen Weg zurueck, und
    die Monatsdateien trugen nicht einmal die Koordinaten als Felder.

    Wozu das gut ist, obwohl der naechtliche Sicherungspunkt eine
    vollstaendige Datenbankkopie ist: Der Sicherungspunkt ist SQLite und
    altert mit dem Programm. Die Monatsdateien sind offenes Zeilen-JSON
    und in zwanzig Jahren noch lesbar. Wer nur noch die hat, soll seine
    Daten wiederbekommen — nicht bloss ansehen koennen.

    Idempotent: Jede Tabelle hat einen eindeutigen Schluessel und wird mit
    INSERT OR IGNORE gefuellt. Zweimal einlesen aendert nichts. Deshalb
    darf man auch gefahrlos in einen Bestand importieren, der schon Daten
    enthaelt — es kommt hinzu, was fehlt.

    `months` ohne Angabe: alles, was im Export-Ordner liegt.
    Rueckgabe: Anzahl neu eingefuegter Zeilen je Art.
    """
    d = export_dir(user)
    if not d.is_dir():
        return {}
    if months is not None:
        months = sorted(set(months))

    erg = {"points": 0, "events": 0, "segments": 0,
           "visits": 0, "activities": 0, "places": 0, "uebergangen": 0}

    def _monat(name: str) -> str:
        return name.split(".", 1)[0]

    # Orte zuerst: Besuche verweisen ueber place_ref darauf.
    for pfad in (d / "places.jsonl.gz", d / "places.jsonl"):
        if pfad.exists():
            erg["places"] += insert_places(user, _read_jsonl(pfad))
            break

    dateien = sorted(f for f in d.iterdir()
                     if f.is_file() and ".jsonl" in f.name and not f.name.startswith("places."))
    for f in dateien:
        m = _monat(f.name)
        if months is not None and m not in months:
            continue
        if ".derived." in f.name:
            besuche, wege = [], []
            for line in _read_jsonl(f):
                art = line.get("kind")
                if art == "visit":
                    besuche.append(line)
                elif art == "activity":
                    wege.append(line)
            erg["visits"] += insert_visits(user, besuche)
            erg["activities"] += insert_activities(user, wege)
            continue

        punkte, ereignisse, abschnitte = [], [], []
        for line in _read_jsonl(f):
            art = line.get("kind") or ""
            if art == "point":
                p = _punkt_aus_zeile(line)
                if p is None:
                    erg["uebergangen"] += 1
                else:
                    punkte.append(p)
            elif art == "event":
                if line.get("type"):
                    ereignisse.append(line)
                else:
                    erg["uebergangen"] += 1
            elif art.startswith("segment:"):
                abschnitte.append({**line, "kind": art.split(":", 1)[1]})
            else:
                erg["uebergangen"] += 1
        erg["points"] += insert_points(user, punkte)
        erg["events"] += insert_events(user, ereignisse)
        erg["segments"] += insert_segments(user, abschnitte)

    logger.info("Trails import %s: %s", user, erg)
    return erg


def export_all_dirty() -> Dict[str, List[str]]:
    """Nachtjob: alle Nutzer, alle geänderten Monate."""
    result = {}
    for user in list_store_users():
        try:
            done = export_months(user)
            if done:
                result[user] = done
        except Exception as e:
            logger.warning("Trails export für %s fehlgeschlagen: %s", user, e)
    return result
