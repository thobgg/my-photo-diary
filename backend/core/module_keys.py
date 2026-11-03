"""
core/module_keys.py — welche Module der Verwalter je Konto freischalten
kann. Eine Wahrheit, ohne Ballast.

Bewusst ohne jeden Import: Diese Menge brauchen auch Werkzeuge, die
FastAPI nicht laden koennen oder wollen — `backend/scripts/manage_users.py`,
das sie sich bis zum 24.09.2026 mit einem "keep in sync"-Kommentar
doppelt hielt. (Bis zum 03.11.2026 hiess die Menge „welche Module Geld
kosten"; die Lizenzschicht MPD Plus ist ausgebaut.)

Memories gehoert seit 20.09.2026 zum Kern: "heute vor X Jahren"
ist das, was MPD von einer Fotogalerie unterscheidet — wer es im freien
Kern nie erlebt, kauft auch nichts dazu. Wie timeline am 03.09. also aus
den kostenpflichtigen Modulen heraus.
"""

MODULE_KEYS = frozenset({"tours", "trails", "search", "stats"})
