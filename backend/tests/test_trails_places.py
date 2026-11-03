"""Ortsnamen nachtragen: Reihenfolge nach verbrachter Zeit, je Ort eine
Abfrage, Antwort vollständig gespeichert. Nominatim wird gemockt — im Test
verlässt nichts den Rechner."""
import config
import pytest

from core import geo_place, trails_places, trails_store

T = 1_650_000_000  # 2022-04-15


@pytest.fixture(autouse=True)
def _schnell(monkeypatch):
    """Kein Warten im Test — der Takt ist anderswo geprüft."""
    monkeypatch.setattr(config, "GEOCODE_INTERVAL_S", 0)
    monkeypatch.setattr(config, "GEOCODE_URL", "https://beispiel.invalid/reverse")


def _besuche(user, spec):
    """spec: (place_ref, anzahl, dauer_s)"""
    rows, t = [], T
    for ref, anzahl, dauer in spec:
        for _ in range(anzahl):
            rows.append({"source": "google", "start_ts": t, "end_ts": t + dauer,
                         "lat": 50.0 + len(ref), "lon": 8.0, "place_ref": ref,
                         "place_name": None, "raw": {}})
            t += dauer + 60
    trails_store.insert_visits(user, rows)


def test_reihenfolge_nach_aufenthaltsdauer(monkeypatch):
    user = "ortetester"
    # kurz+oft gegen lang+selten: die Summe entscheidet, nicht die Anzahl
    _besuche(user, [("KURZ", 20, 60), ("LANG", 2, 40000), ("MITTEL", 3, 3000)])

    offen = trails_store.unnamed_places(user)
    assert [o["place_ref"] for o in offen] == ["LANG", "MITTEL", "KURZ"]
    assert offen[0]["n"] == 2 and offen[0]["seconds"] == 80000

    p = trails_places.plan(user)
    assert p["orte_ohne_namen"] == 3 and p["besuche_betroffen"] == 25
    assert p["davon_ueber_10_min"] == 2          # KURZ liegt unter 10 min

    gefragt = []

    def fake(lat, lon):
        gefragt.append((lat, lon))
        return {"name": f"Ort {len(gefragt)}", "kind": "house", "city": "Teststadt",
                "country": "Deutschland", "raw": {"address": {"city": "Teststadt"}}}
    monkeypatch.setattr(geo_place, "reverse_place", fake)

    # Budget 1: nur der wichtigste Ort wird gefragt
    res = trails_places.backfill(user, budget=1)
    assert res == {"gefragt": 1, "benannt": 1, "ohne_treffer": 0, "offen": 2}
    assert len(gefragt) == 1

    # Der Name erscheint an ALLEN Besuchen dieses Ortes, ohne sie anzufassen
    v = trails_store.query_visits(user, T - 10, T + 10_000_000)
    lang = [x for x in v if x["place_ref"] == "LANG"]
    assert len(lang) == 2 and all(x["place_name"] == "Ort 1" for x in lang)

    # Rest abarbeiten: je Ort genau eine Abfrage, nicht je Besuch
    res = trails_places.backfill(user, budget=50)
    assert res["gefragt"] == 2 and res["offen"] == 0
    assert len(gefragt) == 3          # drei Orte, 25 Besuche


def test_vollstaendige_antwort_wird_gespeichert(monkeypatch):
    user = "ortetester2"
    _besuche(user, [("A", 1, 5000)])
    monkeypatch.setattr(geo_place, "reverse_place", lambda lat, lon: {
        "name": "Waldstück", "kind": "wood", "city": None, "country": "Deutschland",
        "raw": {"osm_id": 4711, "address": {"country": "Deutschland"}}})
    trails_places.backfill(user, budget=5)

    ort = trails_store.get_place(user, "google", "A")
    assert ort["name"] == "Waldstück" and ort["country"] == "Deutschland"
    # Die Art steht als eigenes Feld — Grundlage für „im Wald bei X"
    assert ort["geo"] == "wood"


def test_abgeschaltet_fragt_nichts(monkeypatch):
    user = "ortetester3"
    _besuche(user, [("B", 1, 900)])
    monkeypatch.setattr(config, "GEOCODE_URL", "")
    assert trails_places.backfill(user, budget=10)["gefragt"] == 0
    assert trails_store.get_place(user, "google", "B") is None


def test_namensauswahl_wird_immer_grober():
    """Eigener Name, sonst Adresse, sonst Ortsbegriff — leer nie."""
    f = geo_place._name_aus
    assert f({"name": "Rewe"}) == "Rewe"
    assert f({"namedetails": {"name:de": "Stadtwald"}}) == "Stadtwald"
    assert f({"address": {"road": "Hauptstraße", "house_number": "7"}}) == "Hauptstraße 7"
    assert f({"address": {"road": "Feldweg"}}) == "Feldweg"
    assert f({"address": {"village": "Kleindorf", "state": "Hessen"}}) == "Kleindorf"
    assert f({"display_name": "Irgendwo, Kreis, Land"}) == "Irgendwo"
    assert f({}) is None


def test_verbindungsfehler_bekommt_zweiten_versuch(monkeypatch):
    """Ein ConnectionError wird genau einmal wiederholt; HTTP-Fehler nicht."""
    import requests
    from core import geo_place
    monkeypatch.setattr(config, "GEOCODE_INTERVAL_S", 0)
    monkeypatch.setattr(config, "GEOCODE_URL", "https://beispiel.invalid/reverse")

    class _Antwort:
        def raise_for_status(self): pass
        def json(self): return {"name": "Bäckerei", "address": {"city": "Ahrensburg"}}

    aufrufe = []
    def fake_get(*a, **kw):
        aufrufe.append(1)
        if len(aufrufe) == 1:
            raise requests.exceptions.ConnectionError("Network is unreachable")
        return _Antwort()
    monkeypatch.setattr(geo_place.requests, "get", fake_get)
    r = geo_place.reverse_place(53.67, 10.24)
    assert r and r["name"] == "Bäckerei"
    assert len(aufrufe) == 2

    # Zweimal Verbindungsfehler → None, kein dritter Versuch
    aufrufe.clear()
    def immer_kaputt(*a, **kw):
        aufrufe.append(1)
        raise requests.exceptions.ConnectionError("nope")
    monkeypatch.setattr(geo_place.requests, "get", immer_kaputt)
    assert geo_place.reverse_place(53.67, 10.24) is None
    assert len(aufrufe) == 2

    # HTTP-Fehler: kein Wiederholen
    aufrufe.clear()
    class _Kaputt:
        def raise_for_status(self): raise requests.exceptions.HTTPError("429")
        def json(self): return {}
    monkeypatch.setattr(geo_place.requests, "get", lambda *a, **kw: (aufrufe.append(1), _Kaputt())[1])
    assert geo_place.reverse_place(53.67, 10.24) is None
    assert len(aufrufe) == 1
