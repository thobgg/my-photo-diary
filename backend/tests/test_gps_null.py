"""Aufnahmeort 0°/0° und genullte GPS-Werte gelten als „kein Ort" (01.01.2027).

Anlass: Android gibt einer App ohne das Recht ACCESS_MEDIA_LOCATION Fotos
mit genullten GPS-Werten heraus — gleiche Dateilaenge, aber Breite, Laenge
und Hoehe als 0/0, die Himmelsrichtung als Nullbyte. So kamen die
Sicherungen der eigenen App bis 1.26.3 an (am Emulator mit einem Kunstbild
gemessen). Der Server zeigte dafuer 0.0/0.0 im Info-Blatt, die Statistik
verlor fuer solche Fotos Kamera und Datum, die Erinnerungen rechneten mit
NaN. Die Dateien bleiben unveraendert; geprueft wird nur das Lesen — und
dass sich der Ort danach von Hand nachtragen laesst.
"""
import io
import json
import struct
from urllib.parse import quote

import piexif
from PIL import Image

import config
import stats_scanner
from core import exif as core_exif
from tests.conftest import ADMIN

_ORT = {
    piexif.GPSIFD.GPSLatitudeRef: b"N", piexif.GPSIFD.GPSLatitude: ((48, 1), (8, 1), (1234, 100)),
    piexif.GPSIFD.GPSLongitudeRef: b"E", piexif.GPSIFD.GPSLongitude: ((11, 1), (34, 1), (5678, 100)),
    piexif.GPSIFD.GPSAltitudeRef: 0, piexif.GPSIFD.GPSAltitude: (520, 1),
}
# Echte Nullen einer Kamera ohne Empfang: gueltige Brueche, Wert 0
_KAMERA_NULL = {
    piexif.GPSIFD.GPSLatitudeRef: b"N", piexif.GPSIFD.GPSLatitude: ((0, 1), (0, 1), (0, 1)),
    piexif.GPSIFD.GPSLongitudeRef: b"E", piexif.GPSIFD.GPSLongitude: ((0, 1), (0, 1), (0, 1)),
}


def _jpeg(gps: dict) -> bytes:
    d = {"0th": {piexif.ImageIFD.Make: b"Kunst", piexif.ImageIFD.Model: b"Probe"},
         "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2026:12:24 10:11:12"},
         "GPS": gps, "1st": {}, "thumbnail": None}
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (60, 110, 170)).save(buf, "JPEG", exif=piexif.dump(d))
    return buf.getvalue()


def _genullt(data: bytes) -> bytes:
    """Dasselbe tun wie Android: die WERTE der Ortsangaben mit Nullen
    ueberschreiben, Laenge und Aufbau der Datei bleiben."""
    tiff = data.index(b"Exif\x00\x00") + 6
    assert data[tiff:tiff + 2] == b"MM"          # piexif schreibt Big Endian

    def eintraege(ifd):
        n = struct.unpack(">H", data[tiff + ifd:tiff + ifd + 2])[0]
        for i in range(n):
            pos = tiff + ifd + 2 + 12 * i
            tag, typ, anzahl = struct.unpack(">HHI", data[pos:pos + 8])
            yield tag, typ, anzahl, pos + 8

    gps_ifd = next(struct.unpack(">I", data[w:w + 4])[0]
                   for tag, _, _, w in eintraege(struct.unpack(">I", data[tiff + 4:tiff + 8])[0])
                   if tag == 0x8825)
    out = bytearray(data)
    groesse = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1}
    for tag, typ, anzahl, w in eintraege(gps_ifd):
        laenge = groesse[typ] * anzahl
        ziel = w if laenge <= 4 else tiff + struct.unpack(">I", data[w:w + 4])[0]
        out[ziel:ziel + laenge] = bytes(laenge)
    assert len(out) == len(data) and bytes(out) != data
    return bytes(out)


def _personal(album):
    return config.PHOTO_PATH_SHARED.parent / f"personal-{ADMIN[0]}" / album


def _url(album, filename):
    return f"/api/photo/personal/{quote(album)}/{filename}/exif"


def test_genulltes_muster_ist_das_von_android():
    """Die Nachbildung trifft das am Emulator gemessene Bild: Brueche 0/0,
    Himmelsrichtung Nullbyte."""
    gps = piexif.load(_genullt(_jpeg(_ORT)))["GPS"]
    assert gps[piexif.GPSIFD.GPSLatitude] == ((0, 0), (0, 0), (0, 0))
    assert gps[piexif.GPSIFD.GPSLongitude] == ((0, 0), (0, 0), (0, 0))
    assert gps[piexif.GPSIFD.GPSLatitudeRef] == b"\x00"
    assert gps[piexif.GPSIFD.GPSAltitude] == (0, 0)


def test_info_blatt_nennt_bei_null_keinen_ort(client, login, personal_album):
    login()
    d = _personal(personal_album)
    (d / "echt.jpg").write_bytes(_jpeg(_ORT))
    (d / "genullt.jpg").write_bytes(_genullt(_jpeg(_ORT)))
    (d / "kamera-null.jpg").write_bytes(_jpeg(_KAMERA_NULL))

    echt = client.get(_url(personal_album, "echt.jpg")).json()
    assert abs(echt["gps"]["lat"] - 48.136761) < 1e-5
    assert abs(echt["gps"]["lon"] - 11.582439) < 1e-5
    assert echt["gps"]["altitude"] == 520

    for name in ("genullt.jpg", "kamera-null.jpg"):
        r = client.get(_url(personal_album, name))
        assert r.status_code == 200, r.text
        assert "gps" not in r.json(), (name, r.json().get("gps"))
        # alles andere steht weiter da
        assert r.json()["camera"] == {"make": "Kunst", "model": "Probe"}, name


def test_ort_laesst_sich_an_genullter_datei_nachtragen(client, login, personal_album):
    """Der Weg „fehlende Orte nach und nach ergaenzen": Nadel setzen,
    speichern, der Ort steht in der Datei."""
    login()
    (_personal(personal_album) / "genullt.jpg").write_bytes(_genullt(_jpeg(_ORT)))
    r = client.post(_url(personal_album, "genullt.jpg"), json={"gps": {"lat": 47.5, "lon": 9.75}})
    assert r.status_code == 200, r.text
    gps = client.get(_url(personal_album, "genullt.jpg")).json()["gps"]
    assert abs(gps["lat"] - 47.5) < 1e-4 and abs(gps["lon"] - 9.75) < 1e-4
    assert "altitude" not in gps               # die genullte Hoehe bleibt keine Hoehe


def test_statistik_behaelt_kamera_und_datum(tmp_path):
    (tmp_path / "echt.jpg").write_bytes(_jpeg(_ORT))
    (tmp_path / "genullt.jpg").write_bytes(_genullt(_jpeg(_ORT)))
    (tmp_path / "kamera-null.jpg").write_bytes(_jpeg(_KAMERA_NULL))

    echt = stats_scanner._parse_pillow(tmp_path / "echt.jpg")
    assert echt["has_gps"] is True and (echt["lat"], echt["lon"]) == (48.1368, 11.5824)

    for name in ("genullt.jpg", "kamera-null.jpg"):
        r = stats_scanner._parse_pillow(tmp_path / name)
        assert r["has_gps"] is False and "lat" not in r, (name, r)
        assert r["date"] == "2026-12-24", (name, r)      # vorher: alles weg


def test_erinnerungen_lesen_keinen_ort(tmp_path):
    (tmp_path / "echt.jpg").write_bytes(_jpeg(_ORT))
    (tmp_path / "genullt.jpg").write_bytes(_genullt(_jpeg(_ORT)))
    (tmp_path / "kamera-null.jpg").write_bytes(_jpeg(_KAMERA_NULL))
    lat, lon = core_exif.get_photo_meta(tmp_path / "echt.jpg")["gps"]
    assert abs(lat - 48.136761) < 1e-5 and abs(lon - 11.582439) < 1e-5
    assert core_exif.get_photo_meta(tmp_path / "genullt.jpg")["gps"] is None    # vorher (nan, nan)
    assert core_exif.get_photo_meta(tmp_path / "kamera-null.jpg")["gps"] is None


def test_ist_ort_grenzfaelle():
    assert core_exif.ist_ort(48.1, 11.5)
    assert core_exif.ist_ort(0.0, 11.5)          # Aequator ist ein Ort
    assert core_exif.ist_ort(51.5, 0.0)          # Greenwich auch
    assert core_exif.ist_ort(-0.0001, 0.0)       # knapp daneben bleibt
    assert not core_exif.ist_ort(0, 0)
    assert not core_exif.ist_ort(0.0, -0.0)
    assert not core_exif.ist_ort(float("nan"), 11.5)
    assert not core_exif.ist_ort(None, 11.5)


def test_suedhalbkugel_und_westen_behalten_das_vorzeichen():
    gps = {"GPSLatitudeRef": "S", "GPSLatitude": (33.0, 51.0, 25.0),
           "GPSLongitudeRef": b"W", "GPSLongitude": ((70, 1), (40, 1), (0, 1))}
    lat, lon = core_exif.gps_koordinaten(gps)
    assert abs(lat + 33.856944) < 1e-5 and abs(lon + 70.666667) < 1e-5


def test_gemerkte_null_aus_alten_caches_zaehlt_nicht(client, login):
    """Statistik-Caches aus der Zeit vor dem Filter koennen 0/0 tragen."""
    login()
    base = config.USERS_JSON_PATH.parent / f"personal-{ADMIN[0]}" / "2016 - Null"
    base.mkdir(parents=True, exist_ok=True)
    (base / "a.jpg").write_bytes(_jpeg(_ORT))
    (base / "album.json").write_text(json.dumps(
        {"version": "1.4", "meta": {"title": "Null"}, "elements": []}), encoding="utf-8")
    (base / ".mpd_stats.json").write_text(json.dumps({
        "album": base.name, "photo_count": 2, "scanned_at": "2026-09-05T14:20:00", "photos": [
            {"file": "a.jpg", "date": "2016-03-13", "hour": 14, "has_gps": True, "lat": 48.1, "lon": 11.5},
            {"file": "b.jpg", "date": "2016-03-13", "hour": 15, "has_gps": True, "lat": 0.0, "lon": 0.0},
        ]}), encoding="utf-8")
    data = client.get("/api/photos/geo?space=personal").json()
    assert [p["file"] for p in data["photos"] if p["album"] == base.name] == ["a.jpg"]
