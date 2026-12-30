"""Erinnerungen: Ortsnamen kommen ueber den Zwischenspeicher auf der Platte.

Mit dem reinen RAM-Cache des Geocoders fragte der erste Scan nach jedem
Neustart alle Orte neu ab (1,1 s Abstand je Abfrage).
"""
import json
from datetime import date


def test_scan_fragt_ortsnamen_ueber_geo_reverse(tmp_path, monkeypatch):
    from diary_memories import scanner
    from tests.conftest import make_jpeg

    album = tmp_path / "2020 - Test"
    make_jpeg(album / "a.jpg")
    (album / "album.json").write_text(json.dumps({
        "version": "1.4", "meta": {"title": "Test", "year": 2020},
        "elements": [{"id": "0001", "type": "photo", "file": "a.jpg", "blurhash": "L6Pj0^jE"}],
    }), encoding="utf-8")

    heute = date.today()
    monkeypatch.setattr(scanner, "get_photo_meta_cached", lambda p, d: {
        "date": date(heute.year - 3, heute.month, heute.day), "gps": (48.5, 9.05),
    })
    gefragt = []

    def fake(lat, lon, *a, **k):
        gefragt.append((lat, lon))
        return "Testort"

    monkeypatch.setattr(scanner, "reverse_city", fake)
    # Der RAM-Geocoder darf nicht mehr direkt gerufen werden.
    import core.geocoder as geocoder
    monkeypatch.setattr(geocoder, "get_location",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("direkter Geocoder-Aufruf")))

    bloecke = scanner.scan(tmp_path)
    assert gefragt == [(48.5, 9.05)]
    foto = bloecke[0]["photos"][0]
    assert foto["location"] == "Testort"
    assert foto["blurhash"] == "L6Pj0^jE"
