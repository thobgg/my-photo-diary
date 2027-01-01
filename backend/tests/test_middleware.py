"""Die zwei Zwischenstufen in main.py: Sitzungspruefung und
Sicherheits-Kopfzeilen. Seit 01.01.2027 reine ASGI-Stufen — diese Tests
halten fest, was sich dabei NICHT aendern durfte."""



def test_ohne_sitzung_api_401_seite_umleitung(client):
    r = client.get("/api/albums")
    assert r.status_code == 401
    assert r.json() == {"detail": "Nicht eingeloggt"}
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"


def test_oeffentliche_pfade_ohne_sitzung(client):
    assert client.get("/login").status_code == 200
    assert client.get("/api/version").status_code == 200


def test_sitzung_kommt_im_router_an(client, login):
    """Die Pruefstufe legt die Sitzung am Abruf ab; require_session liest
    sie dort. Beide sehen denselben Abruf."""
    login()
    r = client.get("/api/whoami")
    assert r.status_code == 200
    assert r.json()["user"] == "tester"


def test_kopfzeilen_auf_jeder_antwort(client, login):
    # abgewiesen, oeffentlich, 404 und angemeldet
    antworten = [client.get("/api/albums"), client.get("/login"),
                 client.get("/js/gibt-es-nicht.js")]
    login()
    antworten.append(client.get("/api/albums"))
    for r in antworten:
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "SAMEORIGIN"
        assert "referrer-policy" in r.headers


def test_share_seiten_ohne_referrer(client):
    r = client.get("/share/gibt-es-nicht")
    assert r.headers["referrer-policy"] == "no-referrer"


def test_zeitmessung_sieht_pfad_und_status(client, monkeypatch):
    from core import reqtiming
    gesehen = []
    monkeypatch.setattr(reqtiming, "record",
                        lambda path, ms, status: gesehen.append((path, status, ms)))
    client.get("/api/albums")
    assert gesehen and gesehen[-1][0] == "/api/albums" and gesehen[-1][1] == 401
    assert gesehen[-1][2] >= 0
