"""Umzug aus shared/tours/ (privat/docs/specs/TOURS.md §5): plan aendert nichts,
run verschiebt mit Protokoll, undo stellt den Ausgangszustand wieder her.
Nachgebaute Daten in tmp_path — nie der echte Bestand."""
import hashlib
import json

import pytest

from tests.test_api_tours import gpx_alt, gpx_huawei, _pts


def _tree(base):
    """Alle Dateien samt Inhalt — Vergleich vorher/nachher."""
    return {str(p.relative_to(base)): hashlib.sha1(p.read_bytes()).hexdigest()
            for p in sorted(base.rglob("*")) if p.is_file()}


@pytest.fixture
def bestand(tmp_path, monkeypatch):
    import config
    base = tmp_path / "shared"
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "USERS_JSON_PATH", data / "users.json")
    t = base / "tours"
    t.mkdir(parents=True)
    (base / "#recycle").mkdir()

    (t / "2019-05-12_cycle.gpx").write_text(gpx_alt(_pts(60)), encoding="utf-8")
    (t / "2020-07-01_walk.gpx").write_text(gpx_huawei(_pts(60, lon0=11.3)), encoding="utf-8")
    (t / "2020-07-02_walk.gpx").write_text(gpx_huawei(_pts(5)), encoding="utf-8")   # Stummel
    (t / "ohne-datum.gpx").write_text(gpx_huawei(_pts(60)), encoding="utf-8")

    # schon in ein Album kopiert (so hat /copy bisher gearbeitet) → Dublette
    alb = base / "2021 - Urlaub"
    alb.mkdir()
    (t / "2021-08-01_cycle.gpx").write_text(gpx_huawei(_pts(60, lon0=12.0)), encoding="utf-8")
    (alb / "2021-08-01_cycle.gpx").write_text(gpx_huawei(_pts(60, lon0=12.0)), encoding="utf-8")
    (alb / "album.json").write_text(json.dumps({"meta": {"title": "Urlaub"}, "elements": [
        {"id": "0001", "type": "tour", "file": "2021-08-01_cycle.gpx"}]}), encoding="utf-8")

    # im Ziel liegt schon eine andere Tour gleichen Namens → _1
    (base / "2020").mkdir()
    (base / "2020" / "2020-07-01_walk.gpx").write_text(gpx_huawei(_pts(60, lon0=13.0)), encoding="utf-8")

    # ein Album zeigt per source_album in den alten Ordner → bleibt liegen
    (t / "2022-01-01_run.gpx").write_text(gpx_huawei(_pts(60, lon0=14.0)), encoding="utf-8")
    alb2 = base / "2022 - Verweis"
    alb2.mkdir()
    (alb2 / "album.json").write_text(json.dumps({"meta": {}, "elements": [
        {"id": "0001", "type": "tour", "file": "2022-01-01_run.gpx", "source_album": "tours"}]}),
        encoding="utf-8")
    return base


def test_plan_aendert_nichts(bestand, capsys):
    from scripts.tours_migrate import main
    vorher = _tree(bestand)
    assert main(["plan", "--base", str(bestand)]) == 0
    assert _tree(bestand) == vorher

    out = capsys.readouterr().out
    zusammenfassung = out.split("=== Liste")[0]
    assert "verschieben in Durchlauf: 3" in zusammenfassung
    assert "davon umbenannt (_n):     1" in zusammenfassung
    assert "Dubletten → Papierkorb:   1" in zusammenfassung
    assert "bleiben liegen:           2" in zusammenfassung
    assert "Stummel (nur gezaehlt):   1" in zusammenfassung
    # Die Zusammenfassung ist zum Weitergeben: keine Datei- oder Albumnamen
    assert "Urlaub" not in zusammenfassung and ".gpx" not in zusammenfassung
    assert "2020/2020-07-01_walk_1.gpx" in out


def test_run_ohne_yes_aendert_nichts(bestand):
    from scripts.tours_migrate import main
    vorher = _tree(bestand)
    assert main(["run", "--base", str(bestand)]) == 2
    assert _tree(bestand) == vorher


def test_run_und_undo(bestand, capsys):
    from scripts.tours_migrate import main
    vorher = _tree(bestand)

    assert main(["run", "--yes", "--base", str(bestand)]) == 0
    t = bestand / "tours"
    assert (bestand / "2019" / "2019-05-12_cycle.gpx").is_file()
    assert (bestand / "2020" / "2020-07-01_walk_1.gpx").is_file()
    assert (bestand / "2020" / "2020-07-02_walk.gpx").is_file()       # Stummel: nur gezaehlt
    assert (bestand / "#recycle" / "tours" / "2021-08-01_cycle.gpx").is_file()
    assert (bestand / "2021 - Urlaub" / "2021-08-01_cycle.gpx").is_file()
    # bleiben: ohne Datum, per source_album benutzt → tours/ ist nicht leer
    assert sorted(p.name for p in t.iterdir()) == ["2022-01-01_run.gpx", "ohne-datum.gpx"]

    out = capsys.readouterr().out
    log = out.split("Protokoll: ")[1].strip()
    assert main(["undo", log, "--yes"]) == 0
    assert _tree(bestand) == vorher
    assert not (bestand / "2019").exists()          # neu angelegt → wieder weg
    assert (bestand / "2020").is_dir()              # gab es vorher → bleibt


def test_run_und_undo_mit_leerem_tours(tmp_path, monkeypatch, capsys):
    """tours/ wird entfernt, wenn alles umgezogen ist — und undo legt es wieder an."""
    import config
    from scripts.tours_migrate import main
    monkeypatch.setattr(config, "USERS_JSON_PATH", tmp_path / "users.json")
    base = tmp_path / "shared"
    (base / "tours").mkdir(parents=True)
    (base / "tours" / "2023-03-03_hike.gpx").write_text(gpx_huawei(_pts(60)), encoding="utf-8")
    vorher = _tree(base)

    assert main(["run", "--yes", "--base", str(base)]) == 0
    assert not (base / "tours").exists()
    log = capsys.readouterr().out.split("Protokoll: ")[1].strip()
    assert main(["undo", log, "--yes"]) == 0
    assert _tree(base) == vorher and (base / "tours").is_dir()


def test_ohne_tours_nichts_zu_tun(tmp_path, capsys):
    from scripts.tours_migrate import main
    assert main(["plan", "--base", str(tmp_path)]) == 0
    assert "nichts zu tun" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Knoepfe auf /tours (MPD laeuft auf der NAS als Paket, kein Terminal)
# ---------------------------------------------------------------------------

def test_api_probelauf_umzug_rueckgaengig(client, login, bestand, monkeypatch):
    import config
    monkeypatch.setattr(config, "PHOTO_PATH_SHARED", bestand)
    login()
    vorher = _tree(bestand)

    r = client.get("/api/tours/migrate")
    assert r.status_code == 200, r.text
    s = r.json()["summary"]
    assert s["needed"] and s["move"] == 3 and s["duplicates"] == 1 and s["stay"] == 2
    assert _tree(bestand) == vorher                     # Probelauf aendert nichts
    assert ".gpx" not in json.dumps(s)                  # Zusammenfassung ohne Namen

    r = client.post("/api/tours/migrate/run")
    assert r.status_code == 200, r.text
    log = r.json()["log"]
    assert r.json()["moved"] == 3 and r.json()["recycled"] == 1
    assert log in client.get("/api/tours/migrate").json()["logs"]

    r = client.post("/api/tours/migrate/undo", json={"log": log})
    assert r.status_code == 200, r.text
    assert r.json()["problems"] == []
    assert _tree(bestand) == vorher
    # verbraucht: kein zweites Undo
    assert client.post("/api/tours/migrate/undo", json={"log": log}).status_code == 404


def test_api_umzug_nur_admin_und_nur_eigene_protokolle(client, login, bestand, monkeypatch):
    import config
    from tests.conftest import VIEWER
    monkeypatch.setattr(config, "PHOTO_PATH_SHARED", bestand)
    login(*VIEWER[:2])
    assert client.get("/api/tours/migrate").status_code == 403
    assert client.post("/api/tours/migrate/run").status_code == 403
    login()
    for bad in ("../users.json", "tours-migrate-x.jsonl", "/etc/passwd"):
        assert client.post("/api/tours/migrate/undo", json={"log": bad}).status_code == 404


def test_api_umzug_auf_nur_lesbarem_bestand(client, login, bestand, monkeypatch):
    import config
    import os
    monkeypatch.setattr(config, "PHOTO_PATH_SHARED", bestand)
    monkeypatch.setattr(os, "access", lambda *a, **k: False)
    login()
    vorher = _tree(bestand)
    r = client.post("/api/tours/migrate/run")
    assert r.status_code == 409
    assert _tree(bestand) == vorher


def test_rueckgaengig_nur_14_tage_angeboten(client, login, bestand, monkeypatch):
    """Nach UNDO_DAYS verschwindet der Knopf; das Protokoll bleibt fuers Skript."""
    import config
    from core import tours_migrate as tm
    monkeypatch.setattr(config, "PHOTO_PATH_SHARED", bestand)
    login()
    tm.log_dir().mkdir(parents=True, exist_ok=True)
    alt = tm.log_dir() / "tours-migrate-20200101-120000.jsonl"
    alt.write_text('{"op": "base", "from": "/x", "to": null}\n', encoding="utf-8")

    r = client.get("/api/tours/migrate/logs")
    assert r.status_code == 200 and r.json()["logs"] == [] and r.json()["undo_days"] == 14
    assert client.post("/api/tours/migrate/undo", json={"log": alt.name}).status_code == 404
    assert alt.is_file()                                  # bleibt fuer das Skript
    assert tm.logs() == [alt.name]

    log = client.post("/api/tours/migrate/run").json()["log"]
    assert client.get("/api/tours/migrate/logs").json()["logs"] == [log]
