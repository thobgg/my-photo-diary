#!/usr/bin/env python3
"""Prueft einen Trails-Sicherungspunkt gegen den laufenden Store.

Hintergrund: Gegenstueck zu `trails_admin.py snapshot`. Bevor eine Quelle
geloescht wird — die einzige unumkehrbare Aktion in Trails — soll belegt
sein, dass der Sicherungspunkt den Stand des Stores wirklich enthaelt.
Gefuehl reicht dafuer nicht. Gebaut wurde es im September 2026 vor dem
Abschalten von Dawarich; der Nutzen bleibt fuer jede weitere Quelle.

Aufruf im Container (kurz, damit kein Terminal die Zeile zerlegt):

    docker exec -w /app/backend my-photo-diary \
        python scripts/trails_verify_snapshot.py [nutzer]

Nur lesend. Es wird nichts geaendert und nichts geloescht.
"""
import glob
import os
import sqlite3
import sys

TRAILS_DIR = os.environ.get("MPD_TRAILS_DIR", "/data/trails")


def tables(c):
    return [r[0] for r in c.execute(
        "select name from sqlite_master where type=? order by name", ("table",))]


def counts(c):
    return {n: c.execute("select count(*) from " + n).fetchone()[0]
            for n in tables(c)}


def by_source(c, table):
    """Zeilen je Quelle — zeigt, was ein Loeschen der Quelle kosten wuerde."""
    try:
        return dict(c.execute(
            "select source, count(*) from " + table + " group by source order by source"))
    except sqlite3.OperationalError:
        return {}


def human(n):
    return f"{n/1e6:.1f} MB"


def main():
    user = sys.argv[1] if len(sys.argv) > 1 else "anna"
    orig = os.path.join(TRAILS_DIR, f"{user}.sqlite")
    snaps = sorted(glob.glob(os.path.join(TRAILS_DIR, "snapshot", user, "*.sqlite")))

    if not os.path.exists(orig):
        print(f"FEHLER: kein Store unter {orig}")
        print("Vorhandene Stores:", glob.glob(os.path.join(TRAILS_DIR, "*.sqlite")))
        return 1
    if not snaps:
        print(f"FEHLER: kein Sicherungspunkt unter {TRAILS_DIR}/snapshot/{user}/")
        return 1
    snap = snaps[-1]

    print("Store          :", orig, human(os.path.getsize(orig)))
    print("Sicherungspunkt:", snap, human(os.path.getsize(snap)))
    print()

    co = sqlite3.connect(f"file:{orig}?mode=ro", uri=True)
    cs = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)

    # 1) SQLite prueft die Kopie selbst — der staerkste Einzelnachweis.
    integrity = cs.execute("pragma integrity_check").fetchone()[0]
    print(f"1) Integritaet des Sicherungspunkts : {integrity}")

    # 2) Zeilenzahlen je Tabelle muessen uebereinstimmen.
    a, b = counts(co), counts(cs)
    all_tables = sorted(set(a) | set(b))
    print("\n2) Zeilen je Tabelle")
    print(f"   {'Tabelle':<14}{'Store':>12}{'Kopie':>12}   ")
    ok = True
    for t in all_tables:
        va, vb = a.get(t, "—"), b.get(t, "—")
        same = va == vb
        ok &= same
        print(f"   {t:<14}{va:>12}{vb:>12}   {'ok' if same else 'ABWEICHUNG'}")

    # 3) Was haengt an welcher Quelle? Entscheidungsgrundlage vor dem Loeschen.
    print("\n3) Zeilen je Quelle im Store (nur zur Information)")
    for t in ("points", "visits", "activities", "places", "segments"):
        if t in a:
            src = by_source(co, t)
            if src:
                print(f"   {t:<12}" + "  ".join(f"{k}={v}" for k, v in src.items()))

    print()
    if ok and integrity == "ok":
        print("ERGEBNIS: Der Sicherungspunkt enthaelt denselben Stand wie der Store.")
        print("          Eine Quelle zu loeschen ist damit abgesichert.")
        return 0
    print("ERGEBNIS: ABWEICHUNG — nicht loeschen, erst nachsehen.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
