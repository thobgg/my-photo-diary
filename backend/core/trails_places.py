"""
core/trails_places.py
Ortsnamen nachtragen — für Besuche, die nur eine Kennung tragen.

Anlass: die 8.475 Google-Besuche im Speicher verweisen auf Googles
placeId. Der Export liefert dazu keinen Namen, der steckt bei Google
hinter einer kostenpflichtigen Schnittstelle, deren Bedingungen das
dauerhafte Speichern der Namen nicht decken. Also holen wir die Namen
aus OpenStreetMap, und die dürfen wir behalten (ODbL, Namensnennung).

Drei Dinge machen den Lauf bezahlbar, obwohl der Dienst auf vier
Abfragen je Minute gedrosselt ist:

1. **Je Ort fragen, nicht je Besuch.** Aus 8.475 Besuchen werden ein bis
   drei Tausend Orte, weil Zuhause und Arbeit sich tausendfach
   wiederholen.
2. **Nach verbrachter Zeit sortieren.** Die erste Nacht benennt die
   Orte, an denen ein Leben stattfindet; der lange Schwanz aus
   Einmal-Stopps kommt später oder nie.
3. **Vorher zählen.** `plan()` sagt ohne eine einzige Abfrage, wie viele
   Orte es sind und wie sich die Zeit verteilt.

Die vollständige Antwort wird mitgespeichert, damit eine bessere
Auswahlregel später keine neuen Abfragen kostet.
"""

import logging
from typing import Dict, Optional

import config
from core import geo_place, trails_store

logger = logging.getLogger(__name__)

# Schwelle für „war das ein echter Aufenthalt": gemessen an der
# **durchschnittlichen** Dauer je Besuch, nicht an der Summe. Zwanzigmal
# eine Minute an derselben Ampel ergibt zwanzig Minuten und ist trotzdem
# kein Ort, an dem jemand war.
_KURZ_S = 600


def plan(user: str, *, limit: int = 20000) -> dict:
    """Was wäre zu tun — ohne Netz, in Sekunden beantwortet."""
    offen = trails_store.unnamed_places(user, limit=limit)
    lang = [o for o in offen if (o["seconds"] or 0) / max(1, o["n"]) >= _KURZ_S]
    sekunden = sum(o["seconds"] or 0 for o in offen)
    takt = max(1.0, float(config.GEOCODE_INTERVAL_S))
    return {
        "orte_ohne_namen": len(offen),
        "davon_ueber_10_min": len(lang),
        "besuche_betroffen": sum(o["n"] for o in offen),
        "aufenthalt_stunden": round(sekunden / 3600, 1),
        "abfragen_je_nacht": int(config.GEOCODE_NIGHTLY),
        "geschaetzte_naechte": max(1, -(-len(offen) // max(1, int(config.GEOCODE_NIGHTLY)))),
        "takt_sekunden": takt,
    }


def backfill(user: str, *, budget: Optional[int] = None) -> Dict[str, int]:
    """Bis zu `budget` Orte benennen, die wichtigsten zuerst.

    Jede Antwort wird als Ortszeile abgelegt; die vorhandene Verknüpfung
    in `query_visits`/`top_places` füllt die Namen dann von selbst. Die
    Besuche werden nicht angefasst."""
    budget = int(budget if budget is not None else config.GEOCODE_NIGHTLY)
    if budget <= 0 or not (config.GEOCODE_URL or "").strip():
        return {"gefragt": 0, "benannt": 0, "ohne_treffer": 0, "offen": 0}

    offen = trails_store.unnamed_places(user, limit=budget)
    gefragt = benannt = leer = 0
    for ort in offen:
        antwort = geo_place.reverse_place(ort["lat"], ort["lon"])
        gefragt += 1
        if antwort is None:
            leer += 1
            continue
        trails_store.insert_places(user, [{
            "source": ort["source"], "ext_id": ort["place_ref"],
            "name": antwort["name"], "lat": ort["lat"], "lon": ort["lon"],
            "city": antwort["city"], "country": antwort["country"],
            "geo": antwort["kind"], "raw": antwort["raw"],
        }])
        if antwort["name"]:
            benannt += 1
        else:
            leer += 1

    rest = len(trails_store.unnamed_places(user, limit=20000))
    ergebnis = {"gefragt": gefragt, "benannt": benannt,
                "ohne_treffer": leer, "offen": rest}
    if gefragt:
        logger.info("Trails Ortsnamen %s: %s", user, ergebnis)
    return ergebnis


def backfill_all() -> Dict[str, Dict[str, int]]:
    """Nachtjob: Budget wird unter den Nutzern aufgeteilt, damit ein
    Nutzer mit riesigem Altbestand die anderen nicht aussperrt."""
    nutzer = trails_store.list_store_users()
    if not nutzer:
        return {}
    je = max(1, int(config.GEOCODE_NIGHTLY) // len(nutzer))
    out = {}
    for name in nutzer:
        try:
            uebersicht = plan(name)
            if uebersicht["orte_ohne_namen"]:
                logger.info("Trails Ortsnamen offen %s: %s", name, uebersicht)
                res = backfill(name, budget=je)
                if res["gefragt"]:
                    out[name] = res
        except Exception as e:
            logger.warning("Trails Ortsnamen fuer %s fehlgeschlagen: %s", name, e)
    return out
