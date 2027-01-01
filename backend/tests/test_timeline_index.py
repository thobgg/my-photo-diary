"""Zeitstrahl-Index: Abgleich statt Neubau, mit Gedaechtnis in einer Datei.

Anlass (Log 31.12.2026 / 01.01.2027): Nach jedem Upload und nach jedem
Neustart lief der ganze Dateibaum durch, 18.000 Dateien in 4 bis 35 s.

Der Massstab fuer „richtig" ist `_referenz`: der volle Neubau, wie er bis
3.0.540 im Modul stand. Was der Abgleich liefert, muss in jeder Lage
dasselbe sein."""
import asyncio
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import config
from core import timeline_index
from core.thumb_pipeline import etag_for
from routers.deps import _MEDIA_EXTS, _PHOTO_EXTS
from tests.conftest import make_jpeg


# ── Massstab: der Vollbau bis 3.0.540 ───────────────────────────────────────

def _referenz(base: Path) -> list:
    refs = {}
    album_dirs = [d for d in sorted(base.iterdir())
                  if d.is_dir() and d.name not in {"@eaDir", "#recycle"}
                  and not d.name.startswith(".")]
    kinds = {}
    for album_dir in album_dirs:
        aj = album_dir / "album.json"
        if not aj.is_file():
            kinds[album_dir.name] = "durchlauf" if re.fullmatch(r"\d{4}", album_dir.name) else "folder"
            continue
        kinds[album_dir.name] = "album"
        try:
            data = json.loads(aj.read_text(encoding="utf-8"))
        except Exception:
            continue
        for elem in data.get("elements", []):
            if elem.get("type") not in ("photo", "video") or not elem.get("file"):
                continue
            target = elem.get("source_album") or album_dir.name
            ref = refs.setdefault((target, elem["file"]),
                                  {"locked": True, "resolution": None, "blurhash": None})
            if not elem.get("locked"):
                ref["locked"] = False
            if elem.get("resolution") and not ref["resolution"]:
                ref["resolution"] = elem["resolution"]
            if elem.get("blurhash") and not ref["blurhash"]:
                ref["blurhash"] = elem["blurhash"]
    items = []
    for album_dir in album_dirs:
        for f in album_dir.iterdir():
            if not f.is_file() or f.name.startswith("."):
                continue
            suffix = f.suffix.lower()
            if suffix not in _MEDIA_EXTS:
                continue
            dt, source = timeline_index._resolve_datetime(f, album_dir)
            ref = refs.get((album_dir.name, f.name))
            items.append({
                "dt": dt.strftime("%Y-%m-%dT%H:%M:%S"), "date_source": source,
                "album": album_dir.name, "folder": kinds.get(album_dir.name, "folder"),
                "file": f.name, "type": "photo" if suffix in _PHOTO_EXTS else "video",
                "referenced": ref is not None,
                "locked": bool(ref["locked"]) if ref else False,
                "resolution": ref["resolution"] if ref else None,
                "blurhash": ref.get("blurhash") if ref else None,
                "v": etag_for(f)[:16],
            })
    items.sort(key=lambda i: (i["dt"], i["album"], i["file"]), reverse=True)
    return items


# ── Aufbau ──────────────────────────────────────────────────────────────────

def _altern(base: Path, sekunden: int = 60) -> None:
    """Alle Zeiten in die Vergangenheit legen — frische Eintraege gelten
    dem Index bewusst als unsicher und wuerden jedes Mal neu gelesen."""
    t = time.time() - sekunden
    for root, dirs, files in os.walk(base):
        for n in files + dirs:
            os.utime(os.path.join(root, n), (t, t))
    os.utime(base, (t, t))


def _album(ordner: Path, elements: list) -> None:
    ordner.mkdir(parents=True, exist_ok=True)
    (ordner / "album.json").write_text(json.dumps({"elements": elements}), encoding="utf-8")


@pytest.fixture
def baum(tmp_path, monkeypatch):
    """Ein kleiner Bestand mit allen Faellen, die der Index unterscheidet."""
    base = tmp_path / "bestand"
    reise = base / "2020 - Reise"
    make_jpeg(reise / "p1.jpg")
    make_jpeg(reise / "p2.jpg", color=(1, 2, 3))
    make_jpeg(reise / "2020-05-01_08-00-00.jpg")
    make_jpeg(reise / ".versteckt.jpg")
    (reise / "notiz.txt").write_text("kein Bild")
    _album(reise, [
        {"type": "photo", "file": "p1.jpg", "resolution": [4, 4], "blurhash": "abc"},
        {"type": "photo", "file": "p2.jpg", "locked": True},
        {"type": "text", "text": "zaehlt nicht"},
        {"type": "photo", "file": "2021-03-01_10-00-00.jpg", "source_album": "2021", "locked": True},
    ])
    make_jpeg(base / "2021" / "2021-03-01_10-00-00.jpg")
    (base / "2021" / "2021-03-02_11-00-00.mp4").write_bytes(b"kein echtes Video")
    make_jpeg(base / "Kopie" / "2019-01-01_00-00-00.JPG")
    # Zweite Referenz auf dieselbe Datei, diesmal sichtbar: locked wird False
    _album(base / "2022 - Fest", [
        {"type": "photo", "file": "2021-03-01_10-00-00.jpg", "source_album": "2021",
         "resolution": [8, 8]},
    ])
    make_jpeg(base / "@eaDir" / "x.jpg")
    make_jpeg(base / ".papierkorb" / "y.jpg")
    _altern(base)

    monkeypatch.setattr(config, "TIMELINE_INDEX_PATH", tmp_path / "index.sqlite")
    monkeypatch.setattr(config, "TIMELINE_INDEX_MODE", "sqlite")
    timeline_index._reset_for_tests()
    yield base
    _warten_bis_ruhe(base)
    timeline_index._reset_for_tests()


@pytest.fixture
def gelesen(monkeypatch):
    """Zaehlt, fuer wie viele Dateien der Zeitpunkt neu bestimmt wird."""
    echt = timeline_index._resolve_datetime
    namen = []

    def _zaehlend(f, album_dir):
        namen.append(f.name)
        return echt(f, album_dir)

    monkeypatch.setattr(timeline_index, "_resolve_datetime", _zaehlend)
    return namen


def _warten_bis_ruhe(base) -> None:
    b = timeline_index._bestand(base)
    for _ in range(200):
        with timeline_index._lock:
            if not b.checking:
                return
        time.sleep(0.02)


def _voll_geprueft(base) -> None:
    """Warten, bis der volle Abgleich im Hintergrund durch ist."""
    b = timeline_index._bestand(base)
    for _ in range(200):
        with timeline_index._lock:
            if b.checked_at > 0 and not b.checking:
                return
        time.sleep(0.02)
    raise AssertionError("voller Abgleich kam nicht")


def _neustart() -> None:
    timeline_index._reset_for_tests()


# ── Inhalt ──────────────────────────────────────────────────────────────────

def test_liefert_dasselbe_wie_der_vollbau(baum):
    items = timeline_index.get_index(baum)
    assert items == _referenz(baum)
    assert len(items) == 6
    quer = next(i for i in items if i["album"] == "2021" and i["type"] == "photo")
    assert quer["referenced"] is True and quer["locked"] is False
    assert quer["resolution"] == [8, 8]
    assert {i["folder"] for i in items} == {"album", "durchlauf", "folder"}


def test_nach_neustart_wird_keine_datei_neu_gelesen(baum, gelesen):
    erst = timeline_index.get_index(baum)
    assert len(gelesen) == 6
    _neustart()
    del gelesen[:]

    wieder = timeline_index.get_index(baum)
    assert wieder == erst == _referenz_ohne_zaehlen(baum, gelesen)
    _voll_geprueft(baum)            # auch der volle Abgleich danach liest nichts
    assert gelesen == []


def _referenz_ohne_zaehlen(base, gelesen):
    n = len(gelesen)
    ref = _referenz(base)
    del gelesen[n:]
    return ref


def test_neue_datei_liest_nur_diese(baum, gelesen):
    timeline_index.get_index(baum)
    del gelesen[:]
    make_jpeg(baum / "2021" / "2021-04-01_09-00-00.jpg")
    timeline_index.invalidate_timeline_index()

    items = timeline_index.get_index(baum)
    assert gelesen == ["2021-04-01_09-00-00.jpg"]
    assert items == _referenz_ohne_zaehlen(baum, gelesen)
    assert any(i["file"] == "2021-04-01_09-00-00.jpg" for i in items)


def test_loeschen_umbenennen_neuer_ordner(baum):
    timeline_index.get_index(baum)

    (baum / "2020 - Reise" / "p2.jpg").unlink()
    timeline_index.invalidate_timeline_index()
    assert timeline_index.get_index(baum) == _referenz(baum)

    (baum / "Kopie").rename(baum / "Kopie neu")
    timeline_index.invalidate_timeline_index()
    items = timeline_index.get_index(baum)
    assert items == _referenz(baum)
    assert not any(i["album"] == "Kopie" for i in items)

    make_jpeg(baum / "2023" / "2023-01-01_00-00-00.jpg")
    timeline_index.invalidate_timeline_index()
    assert timeline_index.get_index(baum) == _referenz(baum)

    # … und das alles steht auch nach einem Neustart richtig da
    _neustart()
    assert timeline_index.get_index(baum) == _referenz(baum)


def test_album_json_wirkt_auf_fremden_ordner_ohne_dateien_zu_lesen(baum, gelesen):
    timeline_index.get_index(baum)
    del gelesen[:]
    _album(baum / "2022 - Fest", [
        {"type": "photo", "file": "2019-01-01_00-00-00.JPG", "source_album": "Kopie", "locked": True},
    ])
    timeline_index.invalidate_timeline_index()

    items = timeline_index.get_index(baum)
    assert gelesen == []
    kopie = next(i for i in items if i["album"] == "Kopie")
    assert kopie["referenced"] is True and kopie["locked"] is True
    quer = next(i for i in items if i["album"] == "2021" and i["type"] == "photo")
    assert quer["locked"] is True          # die sichtbare Referenz ist weg
    assert items == _referenz_ohne_zaehlen(baum, gelesen)


def test_album_json_geloescht_macht_ordner_zum_kopierten_ordner(baum):
    timeline_index.get_index(baum)
    (baum / "2022 - Fest" / "album.json").unlink()
    make_jpeg(baum / "2022 - Fest" / "2022-06-01_12-00-00.jpg")
    timeline_index.invalidate_timeline_index()
    items = timeline_index.get_index(baum)
    assert items == _referenz(baum)
    assert next(i for i in items if i["album"] == "2022 - Fest")["folder"] == "folder"


def _ueberschreiben(datei: Path) -> None:
    """Datei an Ort und Stelle ersetzen: Ihre Zeit aendert sich, die des
    Ordners nicht."""
    ordner_zeit = os.stat(datei.parent).st_mtime_ns
    with open(datei, "r+b") as fh:
        fh.seek(0, os.SEEK_END)
        fh.write(b"\0" * 16)
    os.utime(datei.parent, ns=(ordner_zeit, ordner_zeit))


def _v(items, datei):
    return next(i["v"] for i in items if i["file"] == datei)


def test_ueberschriebene_datei_braucht_die_ordnerangabe(baum):
    """Die Grenze des leichten Abgleichs, hier festgehalten: Eine an Ort
    und Stelle ersetzte Datei aendert die Zeit des Ordners nicht. Deshalb
    nennt jede Schreibstelle ihren Ordner."""
    # Das erste Lesen legt im Ordner den EXIF-Cache an; das aendert die
    # Zeit des Ordners, und der naechste Abgleich liest ihn deshalb einmal
    # nach. Erst danach ist der Stand eingeschwungen.
    timeline_index.get_index(baum)
    _altern(baum)
    timeline_index.invalidate_timeline_index()
    vorher = _v(timeline_index.get_index(baum), "p1.jpg")
    _ueberschreiben(baum / "2020 - Reise" / "p1.jpg")

    timeline_index.invalidate_timeline_index()
    assert _v(timeline_index.get_index(baum), "p1.jpg") == vorher

    timeline_index.invalidate_timeline_index(baum / "2020 - Reise")
    items = timeline_index.get_index(baum)
    assert _v(items, "p1.jpg") != vorher
    assert items == _referenz(baum)


def test_voller_abgleich_findet_aenderung_an_der_api_vorbei(baum):
    erst = timeline_index.get_index(baum)
    vorher = _v(erst, "p1.jpg")
    _ueberschreiben(baum / "2020 - Reise" / "p1.jpg")
    make_jpeg(baum / "Kopie" / "2018-01-01_00-00-00.jpg")

    b = timeline_index._bestand(baum)
    with timeline_index._lock:
        b.checked_at = 0.0           # Frist abgelaufen
    assert timeline_index.get_index(baum) is erst      # niemand wartet
    _voll_geprueft(baum)

    items = timeline_index.get_index(baum)
    assert _v(items, "p1.jpg") != vorher
    assert items == _referenz(baum)


def test_zweite_aenderung_im_selben_augenblick_wird_bemerkt(baum):
    """Die Uhr des Dateisystems tickt grob. Kommt direkt nach dem Lesen
    eines Ordners noch eine Datei dazu, kann der Ordner dieselbe Zeit
    tragen wie vorher — ein gerade erst geaenderter Ordner gilt deshalb
    beim naechsten Abgleich noch nicht als bekannt."""
    ordner = baum / "2021"
    os.utime(ordner, None)                       # eben geaendert
    timeline_index.get_index(baum)
    zeit = os.stat(ordner).st_mtime_ns
    make_jpeg(ordner / "2021-06-01_09-00-00.jpg")
    os.utime(ordner, ns=(zeit, zeit))            # als waere es derselbe Tick

    timeline_index.invalidate_timeline_index()
    items = timeline_index.get_index(baum)
    assert any(i["file"] == "2021-06-01_09-00-00.jpg" for i in items)


def test_zweite_album_json_im_selben_augenblick_wird_bemerkt(baum):
    aj = baum / "2022 - Fest" / "album.json"
    os.utime(aj, None)
    timeline_index.get_index(baum)
    zeit, groesse = os.stat(aj).st_mtime_ns, os.stat(aj).st_size
    # gleich lang, anderer Inhalt: die Referenz zeigt jetzt auf das Video
    aj.write_text(aj.read_text(encoding="utf-8").replace(
        "2021-03-01_10-00-00.jpg", "2021-03-02_11-00-00.mp4"), encoding="utf-8")
    assert os.stat(aj).st_size == groesse
    os.utime(aj, ns=(zeit, zeit))

    timeline_index.invalidate_timeline_index()
    items = timeline_index.get_index(baum)
    video = next(i for i in items if i["type"] == "video")
    assert video["referenced"] is True
    assert items == _referenz(baum)


def test_unveraenderter_stand_behaelt_dieselbe_liste(baum):
    """routers/timeline merkt sich die sortierte Gesamtliste je Liste —
    ein Abgleich ohne Fund darf keine neue erzeugen."""
    erst = timeline_index.get_index(baum)
    timeline_index.invalidate_timeline_index()
    assert timeline_index.get_index(baum) is erst


# ── Die Datei ───────────────────────────────────────────────────────────────

def test_kaputte_datei_wird_verworfen(baum, gelesen):
    timeline_index.get_index(baum)
    _neustart()
    Path(config.TIMELINE_INDEX_PATH).write_bytes(b"das ist keine Datenbank" * 50)
    for ext in ("-wal", "-shm"):
        Path(str(config.TIMELINE_INDEX_PATH) + ext).unlink(missing_ok=True)
    del gelesen[:]

    assert timeline_index.get_index(baum) == _referenz_ohne_zaehlen(baum, gelesen)
    assert len(gelesen) == 6                       # einmal alles neu
    _neustart()
    del gelesen[:]
    timeline_index.get_index(baum)
    assert gelesen == []                           # und wieder gemerkt


def test_fremdes_schema_wird_neu_angelegt(baum, gelesen):
    timeline_index.get_index(baum)
    _neustart()
    conn = sqlite3.connect(config.TIMELINE_INDEX_PATH)
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    del gelesen[:]
    assert timeline_index.get_index(baum) == _referenz_ohne_zaehlen(baum, gelesen)
    assert len(gelesen) == 6


def test_ohne_schreibrecht_laeuft_der_index_weiter(baum, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TIMELINE_INDEX_PATH", tmp_path / "datei" / "index.sqlite")
    (tmp_path / "datei").write_text("ein Ordner kann hier nicht entstehen")
    timeline_index._reset_for_tests()
    assert timeline_index.get_index(baum) == _referenz(baum)
    make_jpeg(baum / "2021" / "2021-05-01_09-00-00.jpg")
    timeline_index.invalidate_timeline_index()
    assert timeline_index.get_index(baum) == _referenz(baum)


def test_rueckweg_ram_liest_alles_neu_und_schreibt_nichts(baum, monkeypatch, gelesen):
    monkeypatch.setattr(config, "TIMELINE_INDEX_MODE", "ram")
    timeline_index._reset_for_tests()
    erst = timeline_index.get_index(baum)
    assert erst == _referenz_ohne_zaehlen(baum, gelesen)
    assert not Path(config.TIMELINE_INDEX_PATH).exists()

    vorher = _v(erst, "p1.jpg")
    _ueberschreiben(baum / "2020 - Reise" / "p1.jpg")
    del gelesen[:]
    timeline_index.invalidate_timeline_index()     # ohne Ordnerangabe
    items = timeline_index.get_index(baum)
    assert len(gelesen) == 6
    assert _v(items, "p1.jpg") != vorher


# ── Gleichzeitigkeit ────────────────────────────────────────────────────────

@pytest.fixture
def langsam(monkeypatch, tmp_path):
    """Ersetzt das Lesen des Dateibaums durch einen zaehlenden Abgleich."""
    zaehler = {"n": 0}
    lock = threading.Lock()

    def _abgleich(b, voll, dirty, merken):
        with lock:
            zaehler["n"] += 1
        time.sleep(0.2)
        return True, True, 0, 0

    monkeypatch.setattr(timeline_index, "_abgleich", _abgleich)
    monkeypatch.setattr(timeline_index, "_zusammenbauen", lambda b: [{"lauf": zaehler["n"]}])
    monkeypatch.setattr(config, "TIMELINE_INDEX_PATH", tmp_path / "index.sqlite")
    timeline_index._reset_for_tests()
    yield zaehler
    timeline_index._reset_for_tests()


def test_threads_teilen_sich_einen_abgleich(langsam):
    base = Path("/bestand-a")
    ergebnisse = []
    threads = [threading.Thread(target=lambda: ergebnisse.append(timeline_index.get_index(base)))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert langsam["n"] == 1
    assert all(e is ergebnisse[0] for e in ergebnisse)


def test_routen_teilen_sich_einen_abgleich_und_einen_thread(langsam):
    base = Path("/bestand-b")

    async def _lauf():
        return await asyncio.gather(*(timeline_index.get_index_async(base) for _ in range(8)))

    ergebnisse = asyncio.run(_lauf())
    assert langsam["n"] == 1
    assert all(e is ergebnisse[0] for e in ergebnisse)
    assert timeline_index._pending == {}


def test_zwei_bestaende_laufen_unabhaengig(langsam):
    async def _lauf():
        return await asyncio.gather(timeline_index.get_index_async(Path("/bestand-c")),
                                    timeline_index.get_index_async(Path("/bestand-d")))

    a, b = asyncio.run(_lauf())
    assert langsam["n"] == 2
    assert a is not b


def test_schreiben_waehrend_des_abgleichs_gleicht_noch_einmal_ab(langsam):
    """Wer waehrend des Abgleichs schreibt, muss seine Aenderung sehen."""
    base = Path("/bestand-e")
    ergebnis = []
    t = threading.Thread(target=lambda: ergebnis.append(timeline_index.get_index(base)))
    t.start()
    time.sleep(0.05)                       # Abgleich 1 laeuft
    timeline_index.invalidate_timeline_index()
    t.join()
    assert langsam["n"] == 2
    assert ergebnis[0] == [{"lauf": 2}]
    assert timeline_index.get_index(base) is ergebnis[0]   # liegt jetzt vor
    assert langsam["n"] == 2


def test_fehlgeschlagener_abgleich_verliert_die_faelligkeit_nicht(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TIMELINE_INDEX_PATH", tmp_path / "index.sqlite")
    timeline_index._reset_for_tests()
    base = tmp_path / "gibt-es-nicht"
    with pytest.raises(OSError):
        timeline_index.get_index(base)
    base.mkdir()
    make_jpeg(base / "2021" / "2021-01-01_00-00-00.jpg")
    assert len(timeline_index.get_index(base)) == 1
    timeline_index._reset_for_tests()


def test_ordnerangabe_trifft_auch_ueber_eine_andere_schreibweise(baum, tmp_path):
    """Die Schreibstellen loesen ihren Pfad teils auf (resolve), der
    Zeitstrahl nicht — auf der NAS ist der persoenliche Bestand unter zwei
    Schreibweisen erreichbar. Die Angabe muss trotzdem ankommen."""
    ueber_link = tmp_path / "verknuepfung"
    ueber_link.symlink_to(baum, target_is_directory=True)
    timeline_index.get_index(ueber_link)
    _altern(baum)
    timeline_index.invalidate_timeline_index()
    vorher = _v(timeline_index.get_index(ueber_link), "p1.jpg")

    _ueberschreiben(baum / "2020 - Reise" / "p1.jpg")
    timeline_index.invalidate_timeline_index((ueber_link / "2020 - Reise").resolve())
    assert _v(timeline_index.get_index(ueber_link), "p1.jpg") != vorher
    _warten_bis_ruhe(ueber_link)
