#!/usr/bin/env python3
"""Trails-Verwaltung ohne Oberflaeche: Quellen zeigen, Sicherungspunkt
ziehen, eine Quelle loeschen, das Archiv zurueckspielen. Fuer die Faelle,
in denen weder Web (hat keine Quellenverwaltung) noch App zur Hand sind —
und fuer den Betrieb im SPK.

Aufruf im Container:
    docker exec -w /app/backend my-photo-diary python scripts/trails_admin.py sources anna
    docker exec -w /app/backend my-photo-diary python scripts/trails_admin.py snapshot anna
    docker exec -w /app/backend my-photo-diary python scripts/trails_admin.py delete-source anna dawarich --yes
    docker exec -w /app/backend my-photo-diary python scripts/trails_admin.py import-archive anna
    docker exec -w /app/backend my-photo-diary python scripts/trails_admin.py import-archive anna 2019-07 2019-08

Loeschen ist endgueltig (Praefix, `google` trifft auch `google:h1`), darum
--yes Pflicht — und vorher IMMER ein Sicherungspunkt (VACUUM INTO, liegt
unter /data/trails/snapshot/<nutzer>/). Dieselben Funktionen wie hinter
/api/trails/sources, /snapshot, /sources/delete (core/trails_store.py).

`import-archive` liest die Monatsdateien aus /data/trails/export/<nutzer>/
zurueck in den Bestand. Es ist der Weg fuer den Fall, dass nur noch das
Archiv da ist — der Sicherungspunkt ist SQLite und altert mit dem
Programm, die Monatsdateien sind offenes Zeilen-JSON. Gefahrlos: Jede
Tabelle hat einen eindeutigen Schluessel, es kommt nur hinzu, was fehlt,
und zweimal aufgerufen aendert sich nichts. Ohne Monatsangabe wird alles
gelesen, was im Ordner liegt.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import trails_store  # noqa: E402


def _usage() -> int:
    print(__doc__)
    return 2


def main(argv) -> int:
    if len(argv) < 2:
        return _usage()
    cmd, user = argv[0], argv[1]
    # Beim Zurueckspielen darf es den Bestand noch NICHT geben — das ist
    # ja der Fall, um den es geht. Die Monatsdateien liegen unabhaengig
    # von der Datenbank im Export-Ordner.
    if cmd == "import-archive":
        d = trails_store.export_dir(user)
        if not d.is_dir():
            print(f"Kein Archiv unter {d}")
            return 1
        dateien = sorted(f.name for f in d.iterdir() if ".jsonl" in f.name)
        if not dateien:
            print(f"Archivordner {d} ist leer.")
            return 1
        monate = argv[2:] or None
        print(f"Lese {len(dateien)} Datei(en) aus {d}"
              + (f", nur Monate: {', '.join(monate)}" if monate else ""))
        res = trails_store.import_months(user, monate)
        print("Eingelesen:", res)
        if res.get("uebergangen"):
            print(f"  {res['uebergangen']} Zeile(n) uebergangen — meist alte "
                  "Dateien ohne Koordinaten als Feld (vor dem 15.09.2026).")
        return 0

    if user not in trails_store.list_store_users():
        print(f"Kein Trails-Speicher fuer '{user}'. Vorhanden: {', '.join(trails_store.list_store_users()) or '-'}")
        return 1

    if cmd == "sources":
        rows = trails_store.source_stats(user)
        if not rows:
            print("Keine Quellen.")
            return 0
        print(f"{'Quelle':<12}{'Punkte':>9}{'Besuche':>9}{'Wege':>7}{'Orte':>7}  Zeitraum")
        for r in rows:
            print(f"{r['source']:<12}{r['points']:>9}{r['visits']:>9}{r['activities']:>7}{r['places']:>7}  "
                  f"{r.get('first_ts')} – {r.get('last_ts')}")
        return 0

    if cmd == "snapshot":
        res = trails_store.create_snapshot(user)
        print("Sicherungspunkt:", res)
        return 0 if res else 1

    if cmd == "delete-source":
        if len(argv) < 3:
            return _usage()
        source = argv[2]
        if "--yes" not in argv:
            print(f"Wuerde Quelle '{source}' (Praefix) fuer '{user}' ENDGUELTIG loeschen. "
                  "Mit --yes bestaetigen — vorher 'snapshot' ziehen.")
            return 1
        res = trails_store.delete_source(user, source)
        print("Geloescht:", res)
        return 0

    return _usage()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
