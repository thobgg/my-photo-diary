"""
core/geo_place.py
Rückwärtssuche auf Gebäudeebene (OpenStreetMap).

Abgrenzung zu `geo_reverse` / `core.geocoder`: die fragen auf
Zoomstufe 10 und liefern die Stadt — richtig für die Erinnerungsfunktion
(„Oberstdorf"), zu grob für einen Besuch. Hier wird auf Zoomstufe 18
gefragt, damit ein Laden, ein Gebäude oder ein benannter Wald heraus-
kommt. Eigene Funktion statt eines Parameters, weil auch der
Zwischenspeicher getrennt gehalten werden muss.

Regeln des öffentlichen Dienstes (geprüft 05.09.2026,
operations.osmfoundation.org/policies/nominatim/):
- Einzelabfragen höchstens 1/s, **Stapelläufe 4/min** — deshalb die
  Vorgabe von 15 s Abstand in `config.GEOCODE_INTERVAL_S`.
- Einfädig, eine Maschine, Ergebnisse lokal zwischenspeichern.
- Kennung, die die Anwendung benennt.
- Verboten und mit Sperre bewehrt: automatische Vervollständigung und
  systematische Abfragen, namentlich rasterbasierte Rückwärtssuchen.
  Wir fragen ausschließlich Orte ab, an denen der Nutzer wirklich war,
  jeden genau einmal.

Datenschutz: hinausgeschickt wird nur das Koordinatenpaar. Kein
Nutzername, keine Zeit, kein Verweis auf die eigene Seite. Wer gar nichts
hinausschicken will, betreibt eine eigene Instanz oder leert
`MPD_GEOCODE_URL`.

Die **vollständige Antwort** wird an den Aufrufer zurückgegeben und dort
gespeichert. Eine bessere Auswahlregel kostet später dadurch keine
einzige neue Abfrage.
"""

import logging
import threading
import time
from typing import Optional

import requests

import config

logger = logging.getLogger(__name__)

_TIMEOUT = 20
_HEADERS = {"User-Agent": "MyPhotoDiary/2 (selbstgehosteter Fotokalender; "
                          "Kontakt ueber den Betreiber der Instanz)"}

_lock = threading.Lock()
_letzte = 0.0

# Reihenfolge der Auswahl: das benannte Objekt selbst, dann die Adresse,
# dann immer gröber. Leer ist die Antwort nie.
_ORT_FELDER = ("neighbourhood", "hamlet", "suburb", "village", "town",
               "city", "municipality", "county", "state")


def _warten() -> None:
    global _letzte
    abstand = max(0.0, float(config.GEOCODE_INTERVAL_S))
    seit = time.time() - _letzte
    if seit < abstand:
        time.sleep(abstand - seit)
    _letzte = time.time()


def _name_aus(antwort: dict) -> Optional[str]:
    """Bestes Etikett aus der Antwort. Reihenfolge: eigener Name des
    Objekts (Laden, Gebäude, Wald), sonst Straße mit Hausnummer, sonst
    der nächstgrößere Ortsbegriff."""
    name = (antwort.get("name") or "").strip()
    if name:
        return name
    namen = antwort.get("namedetails") or {}
    for schluessel in ("name:de", "name"):
        if namen.get(schluessel):
            return namen[schluessel].strip()
    adresse = antwort.get("address") or {}
    strasse = adresse.get("road") or adresse.get("footway") or adresse.get("path")
    if strasse:
        nr = adresse.get("house_number")
        return f"{strasse} {nr}".strip() if nr else strasse
    for feld in _ORT_FELDER:
        if adresse.get(feld):
            return adresse[feld]
    zeige = (antwort.get("display_name") or "").split(",")[0].strip()
    return zeige or None


def reverse_place(lat: float, lon: float) -> Optional[dict]:
    """Koordinate → {name, kind, city, country, raw} oder None.

    Wartet vor jeder Abfrage den eingestellten Abstand ab. Ist
    `GEOCODE_URL` leer, wird nichts abgefragt und None zurückgegeben."""
    ziel = (config.GEOCODE_URL or "").strip()
    if not ziel or lat is None or lon is None:
        return None
    # Ein Verbindungsfehler bekommt EINEN zweiten Versuch, im selben Takt.
    # Anlass 08.09.2026: rund 2 % der Abfragen scheiterten mit „Network
    # is unreachable" — Nominatim ist auch per IPv6 erreichbar; hat die
    # NAS keine IPv6-Route, blieb gelegentlich der Rueckfall
    # auf IPv4 aus. Der Ort waere in der naechsten Nacht ohnehin wieder
    # drangekommen; der zweite Versuch spart nur das Kontingent. Kein
    # Wiederholen bei HTTP-Fehlern (429, 5xx): das waere Draengeln.
    with _lock:
        for versuch in (1, 2):
            _warten()
            try:
                antwort = requests.get(ziel, params={
                    "lat": lat, "lon": lon, "format": "jsonv2", "zoom": 18,
                    "addressdetails": 1, "namedetails": 1,
                    "accept-language": config.GEOCODE_LANG,
                }, headers=_HEADERS, timeout=_TIMEOUT)
                antwort.raise_for_status()
                daten = antwort.json()
                break
            except requests.exceptions.ConnectionError as e:
                if versuch == 1:
                    logger.info("Rueckwaertssuche (%.5f,%.5f): Verbindung "
                                "fehlgeschlagen, zweiter Versuch", lat, lon)
                    continue
                logger.warning("Rueckwaertssuche (%.5f,%.5f) fehlgeschlagen: %s",
                               lat, lon, e)
                return None
            except Exception as e:
                logger.warning("Rueckwaertssuche (%.5f,%.5f) fehlgeschlagen: %s",
                               lat, lon, e)
                return None
    if not isinstance(daten, dict) or daten.get("error"):
        return None
    adresse = daten.get("address") or {}
    return {
        "name": _name_aus(daten),
        # Art des Objekts, z. B. wood, meadow, supermarket, house — damit
        # eine Ansicht „im Wald bei X" schreiben kann statt falsch genau.
        "kind": daten.get("type") or daten.get("category") or daten.get("class"),
        "city": (adresse.get("city") or adresse.get("town")
                 or adresse.get("village") or adresse.get("municipality")),
        "country": adresse.get("country"),
        "raw": daten,
    }
