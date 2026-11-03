"""Das Archiv muss in beide Richtungen gehen.

Die Monatsdateien unter `export/<user>/YYYY-MM.jsonl.gz` sind das
Langzeitarchiv: offenes Zeilen-JSON, lesbar auch ohne MPD. Der Kopf von
`trails_store` verspricht „der Store ist daraus jederzeit neu aufbaubar" —
geschrieben war dafuer bis zum 15.09.2026 nur die eine Richtung.

Diese Tests halten beides fest: dass der Export die Spalten mitschreibt
(nicht nur die Originalnachricht) und dass `import_months()` daraus
wieder einen vollstaendigen Bestand macht.
"""
import uuid

from core import trails_store


def _nutzer():
    return f"arch-{uuid.uuid4().hex[:8]}"


def _punkte(t0, quelle="google"):
    """Punkte einer Quelle, deren Originalnachricht KEINE lat/lon traegt.

    Genau der Fall, an dem das alte Format scheiterte: Bei OwnTracks
    stehen die Koordinaten in der Nachricht selbst, bei allem aus Google
    oder Dawarich nicht. Wer nur die Nachricht archiviert, verliert sie.
    """
    return [{"source": quelle, "device": "d1", "tst": t0 + i * 60,
             "lat": 48.0 + i * 0.001, "lon": 11.0 + i * 0.001,
             # tz_offset in MINUTEN (siehe trails_timeline._iso), nicht
             # Sekunden: 120 = +2 h. Mit 7200 landete der Monatsschluessel
             # fuenf Tage spaeter und damit im Folgemonat.
             "acc": 7, "alt": 500 + i, "tz_offset": 120,
             "raw": {"herkunft": "timeline", "nr": i}}
            for i in range(10)]


def test_export_schreibt_die_spalten_mit():
    """Eine Rohzeile traegt lat/lon als Feld — nicht nur in der Nachricht."""
    user = _nutzer()
    t0 = 1_780_000_000
    trails_store.insert_points(user, _punkte(t0))
    monate = trails_store.export_months(user)
    assert monate, "Export hat nichts geschrieben"

    dateien = [f for f in trails_store.export_dir(user).iterdir()
               if ".derived." not in f.name and not f.name.startswith("places.")]
    assert dateien
    zeilen = list(trails_store._read_jsonl(dateien[0]))
    punkte = [z for z in zeilen if z.get("kind") == "point"]
    assert punkte, "keine Punktzeilen im Archiv"
    for z in punkte:
        assert z["lat"] is not None and z["lon"] is not None
        assert "id" not in z, "interne Zeilennummer gehoert nicht ins Archiv"
    assert any(abs(z["lat"] - 48.0) < 1e-9 for z in punkte)


def test_import_stellt_den_bestand_wieder_her():
    """Export, Bestand loeschen, Import — und alles ist wieder da."""
    user = _nutzer()
    t0 = 1_780_000_000
    trails_store.insert_points(user, _punkte(t0))
    trails_store.insert_events(user, [
        {"source": "owntracks", "device": "d1", "tst": t0 + 5,
         "type": "transition", "raw": {"event": "enter"}}])
    trails_store.insert_segments(user, [
        {"source": "google", "kind": "timelinePath", "start_ts": t0,
         "end_ts": t0 + 600, "tz_offset": 120, "raw": {"n": 3}}])
    trails_store.export_months(user)

    vorher = trails_store.status(user)
    trails_store.delete_source(user, "google")
    trails_store.delete_source(user, "owntracks")
    assert trails_store.status(user)["points"] == 0

    erg = trails_store.import_months(user)
    assert erg["points"] == 10
    assert erg["segments"] == 1
    assert erg["uebergangen"] == 0
    assert trails_store.status(user)["points"] == vorher["points"]


def test_import_ist_wiederholbar():
    """Zweimal einlesen darf nichts doppeln — jede Tabelle hat einen
    eindeutigen Schluessel, gefuellt wird mit INSERT OR IGNORE."""
    user = _nutzer()
    t0 = 1_780_000_000
    trails_store.insert_points(user, _punkte(t0))
    trails_store.export_months(user)
    trails_store.delete_source(user, "google")

    erst = trails_store.import_months(user)
    stand = trails_store.status(user)["points"]
    zweit = trails_store.import_months(user)

    assert erst["points"] == 10
    assert zweit["points"] == 0, "zweiter Lauf hat Zeilen hinzugefuegt"
    assert trails_store.status(user)["points"] == stand


def test_altes_format_wird_noch_gelesen():
    """Dateien von vor dem 15.09.2026 tragen nur die Originalnachricht.

    Wo die Koordinaten enthaelt (OwnTracks), kommen die Punkte zurueck;
    wo nicht, wird die Zeile gezaehlt und uebergangen — lieber eine Luecke
    als ein Punkt auf Null Grad Nord.
    """
    user = _nutzer()
    t0 = 1_780_000_000
    d = trails_store.export_dir(user)
    d.mkdir(parents=True, exist_ok=True)
    monat = "2026-05"
    alt = [
        # OwnTracks-Stil: Koordinaten stecken in der Nachricht
        {"kind": "point", "source": "owntracks", "device": "d1",
         "tst": t0 + 1, "raw": {"lat": 48.1, "lon": 11.1, "acc": 5}},
        # Google-Stil: die Nachricht weiss nichts von lat/lon
        {"kind": "point", "source": "google", "device": "",
         "tst": t0 + 2, "raw": {"herkunft": "timeline"}},
    ]
    trails_store._write_jsonl(d / f"{monat}.jsonl.gz", alt)

    erg = trails_store.import_months(user, [monat])
    assert erg["points"] == 1, "OwnTracks-Zeile kam nicht zurueck"
    assert erg["uebergangen"] == 1, "unrettbare Zeile wurde nicht gezaehlt"


def test_kaputte_zeile_kostet_nur_sich_selbst():
    """Eine beschaedigte Zeile darf den Rest der Datei nicht mitnehmen."""
    user = _nutzer()
    d = trails_store.export_dir(user)
    d.mkdir(parents=True, exist_ok=True)
    pfad = d / "2026-06.jsonl"
    pfad.write_text(
        '{"kind":"point","source":"google","device":"","tst":1780000001,'
        '"lat":48.0,"lon":11.0,"raw":{}}\n'
        'das hier ist kein JSON\n'
        '{"kind":"point","source":"google","device":"","tst":1780000002,'
        '"lat":48.1,"lon":11.1,"raw":{}}\n',
        encoding="utf-8")

    erg = trails_store.import_months(user, ["2026-06"])
    assert erg["points"] == 2, "die heilen Zeilen kamen nicht durch"
