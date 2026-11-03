#!/usr/bin/env python3
"""Umzug der Touren aus shared/tours/ in die Durchlauf-Ordner der Jahre
(privat/docs/specs/TOURS.md §5) — Notausgang ohne Oberflaeche. Der gewoehnliche
Weg sind die Knoepfe auf /tours (Admin); beide rufen core/tours_migrate.py.

Aufruf im Container:
    Werkbank (Fotos nur lesend eingehaengt, kann nichts veraendern):
      docker exec -w /app/backend mpd-lokal python scripts/tours_migrate.py plan
    NAS:
      docker exec -w /app/backend syno-mpd python scripts/tours_migrate.py plan
      docker exec -w /app/backend syno-mpd python scripts/tours_migrate.py run --yes
      docker exec -w /app/backend syno-mpd python scripts/tours_migrate.py undo /data/tours-migrate/<datei>.jsonl --yes

plan   Probelauf. Aendert nichts. Oben die Zusammenfassung — nur Zahlen und
       Fehlertexte, die man weitergeben kann —, darunter die Liste mit
       Datei- und Albumnamen. `--kurz` laesst die Liste weg.
run    Fuehrt den Plan aus. Jede Bewegung steht als „von → nach" im
       Protokoll unter /data/tours-migrate/. Geloescht wird nichts:
       verschoben in den Durchlauf, Dubletten in den Papierkorb. Gibt es
       keinen Papierkorb, bleiben Dubletten liegen. tours/ wird nur
       entfernt, wenn es danach leer ist.
undo   Dreht einen Lauf anhand seines Protokolls zurueck, rueckwaerts.
       Ueberschreibt nichts: Liegt am alten Platz schon wieder eine Datei,
       bleibt dieser Schritt aus und wird gemeldet.

Die Regeln stehen im Kopf von core/tours_migrate.py.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from core import tours_migrate as tm  # noqa: E402


def print_plan(plan: dict, kurz: bool) -> None:
    s = tm.summarize(plan)
    print("=== Zusammenfassung (kann weitergegeben werden) ===")
    if not s["needed"]:
        print("Kein Ordner tours/ — nichts zu tun.")
        return
    print(f"verschieben in Durchlauf: {s['move']}"
          + (f" (Jahre {s['years'][0]}–{s['years'][1]}, {s['year_folders']} Ordner)" if s["years"] else ""))
    print(f"davon umbenannt (_n):     {s['renamed']}")
    print(f"Dubletten → Papierkorb:   {s['duplicates']}")
    print(f"bleiben liegen:           {s['stay']}")
    print(f"Stummel (nur gezaehlt):   {s['stubs']}")
    print(f"Datum Name ≠ Trackpunkt:  {s['date_mismatch']}")
    print(f"Fehler:                   {len(s['errors'])}")
    for e in s["errors"]:
        print(f"  ! {e}")
    if kurz:
        return

    print()
    print("=== Liste (nur fuer dich — enthaelt Namen) ===")
    for st in plan["steps"]:
        if st["op"] == "move":
            print(f"  verschieben  {st['file']}  →  {st['to']}")
    for st in plan["steps"]:
        if st["op"] == "recycle":
            print(f"  Papierkorb   {st['file']}  (gleich wie {st['of']})")
    for st in plan["stay"]:
        extra = f": {', '.join(st['albums'])}" if st.get("albums") else ""
        print(f"  bleibt       {st['file']}  ({st['why']}{extra})")
    for st in plan["stubs"]:
        print(f"  Stummel      {st['file']}  ({st['why']})")
    for st in plan["date_mismatch"]:
        print(f"  Datum?       {st['file']}  (erster Trackpunkt {st['trackpunkt']})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["plan", "run", "undo"])
    ap.add_argument("log", nargs="?", help="Protokoll (nur undo)")
    ap.add_argument("--yes", action="store_true", help="run/undo wirklich ausfuehren")
    ap.add_argument("--kurz", action="store_true", help="plan: nur die Zusammenfassung")
    ap.add_argument("--base", default=None, help="Bestand (Vorgabe: MPD_PHOTO_SHARED)")
    a = ap.parse_args(argv)
    base = Path(a.base or config.PHOTO_PATH_SHARED)

    if a.cmd == "plan":
        print_plan(tm.make_plan(base), a.kurz)
        return 0
    if a.cmd == "run":
        plan = tm.make_plan(base)
        print_plan(plan, kurz=True)
        if not a.yes:
            print("\nNichts veraendert. Ausfuehren mit --yes.")
            return 2
        if not os.access(base, os.W_OK):
            print(f"{base} ist nicht beschreibbar (Werkbank?) — run nur auf der NAS.")
            return 1
        r = tm.run(base, plan)
        for p in r["problems"]:
            print(f"  ! {p}")
        print(f"verschoben {r['moved']}, Papierkorb {r['recycled']}, uebersprungen {r['skipped']}"
              + (", tours/ entfernt" if r["tours_removed"] else ", tours/ bleibt (nicht leer)")
              + ("" if r["recycle"] else " — KEIN Papierkorb, Dubletten liegen noch in tours/"))
        print(f"Protokoll: {tm.log_dir() / r['log']}")
        return 0
    if not a.log:
        ap.error("undo braucht den Pfad zum Protokoll")
    if not a.yes:
        print("Nichts veraendert. Zurueckdrehen mit --yes.")
        return 2
    r = tm.undo(Path(a.log))
    for p in r["problems"]:
        print(f"  ! {p}")
    print(f"zurueck {r['back']}, nicht moeglich {len(r['problems'])}")
    return 0 if not r["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
