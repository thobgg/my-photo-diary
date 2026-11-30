"""EXIF-Schreiben und Info-Blatt (13.11.2026).

1. GPS/Datum landen in der ORIGINALDATEI, auch wenn das eingebettete
   EXIF-Vorschaubild groesser als 64 kB ist. piexif.dump brach dann mit
   „Given thumbnail is too large. max 64kB" ab, und fuer genau diese Fotos
   liess sich nichts schreiben (Rueckmeldung vom Geraet).
2. GET …/exif liefert `file_size` (Bytes), auch ohne EXIF-Daten.
3. GET …/exif liefert `has_backup`: liegt ein Stand vor der letzten
   Aenderung daneben (30.11.2026)?
"""
import io
import random
from urllib.parse import quote

import piexif
import pytest
from PIL import Image

import config
from tests.conftest import ADMIN


def _url(album, filename="p1.jpg"):
    return f"/api/photo/personal/{quote(album)}/{filename}/exif"


def _source(album, filename="p1.jpg"):
    return config.PHOTO_PATH_SHARED.parent / f"personal-{ADMIN[0]}" / album / filename


def _grosse_vorschau() -> bytes:
    """Echtes JPEG deutlich ueber 64 kB (Rauschen laesst sich nicht
    komprimieren). piexif prueft die Vorschau erst auf JPEG-Form, dann auf
    Groesse — ein Byte-Stummel liefe in „Wrong JPEG data" statt in die Grenze."""
    rnd = random.Random(7)
    img = Image.new("RGB", (200, 200))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(200 * 200)])
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=100)
    data = buf.getvalue()
    assert len(data) > 64000, len(data)
    return data


def test_exif_get_carries_file_size(client, login, personal_album):
    login()
    r = client.get(_url(personal_album))
    assert r.status_code == 200
    body = r.json()
    assert body["file_size"] == _source(personal_album).stat().st_size
    # Das Mini-JPEG der Fixtures hat keine EXIF — die Groesse kommt trotzdem.
    assert body["file_size"] > 0


def test_exif_write_gps_goes_into_the_original(client, login, personal_album):
    login()
    src = _source(personal_album)
    r = client.post(_url(personal_album), json={"gps": {"lat": 48.1375, "lon": 11.5755}})
    assert r.status_code == 200, r.text
    assert r.json()["wrote_exif"] is True
    # Nachlesen aus derselben Datei
    r = client.get(_url(personal_album))
    gps = r.json()["gps"]
    assert abs(gps["lat"] - 48.1375) < 1e-4
    assert abs(gps["lon"] - 11.5755) < 1e-4
    # Sicherung liegt daneben
    assert any(p.suffix == ".bak" for p in src.parent.iterdir())


def test_exif_write_survives_oversized_embedded_thumbnail(client, login, personal_album, monkeypatch):
    """piexif kann ein >64-kB-Vorschaubild nicht selbst erzeugen (dump
    verweigert es), darum wird load() so verpackt, dass es eines meldet —
    wie bei Fotos aus Kameras, die grosse Vorschauen einbetten."""
    echt = piexif.load

    def mit_grosser_vorschau(*a, **k):
        d = echt(*a, **k)
        d["thumbnail"] = _grosse_vorschau()
        d["1st"] = {piexif.ImageIFD.Compression: 6}
        return d

    monkeypatch.setattr(piexif, "load", mit_grosser_vorschau)

    login()
    r = client.post(_url(personal_album), json={"gps": {"lat": 32.65, "lon": -16.91}})
    assert r.status_code == 200, r.text
    assert r.json()["wrote_exif"] is True

    # Ohne den Guard stuende hier der piexif-Fehler; so ist GPS drin und
    # die Vorschau weg (sie war entbehrlich).
    gps = client.get(_url(personal_album)).json()["gps"]
    assert abs(gps["lat"] - 32.65) < 1e-4
    assert abs(gps["lon"] - (-16.91)) < 1e-4
    # echt statt piexif.load: der Monkeypatch ist hier noch aktiv.
    assert echt(str(_source(personal_album))).get("thumbnail") is None


def test_exif_write_without_guard_would_fail(monkeypatch):
    """Gegenprobe fuer die Gegenprobe: piexif lehnt das grosse Vorschaubild
    tatsaechlich ab — sonst testete der Test oben eine Vermutung."""
    with pytest.raises(ValueError, match="thumbnail"):
        piexif.dump({"0th": {}, "Exif": {}, "GPS": {}, "1st": {},
                     "thumbnail": _grosse_vorschau()})


def test_exif_get_meldet_ob_es_eine_sicherung_gibt(client, login, personal_album):
    login()
    assert client.get(_url(personal_album)).json()["has_backup"] is False
    bak = _source(personal_album).with_name("p1.jpg.bak")
    bak.write_bytes(_source(personal_album).read_bytes())
    try:
        assert client.get(_url(personal_album)).json()["has_backup"] is True
    finally:
        bak.unlink(missing_ok=True)
