"""
routers/paketquelle.py — Paketquelle fuer das Synology-Paket-Zentrum, nur im Heimnetz

GET /paketquelle/index.json    Liste fuer DSM (Version, Download-Link, md5)
GET /paketquelle/{datei}       das Paket selbst und die Symbole

Anlass (13.10.2026): webtrees zeigt Updates im Paket-Zentrum von
selbst an, MPD musste jedes Mal per „Manuelle Installation" eingespielt
werden. webtrees legt seine Quelle oeffentlich auf GitHub Pages; MPD
liefert die Quelle selbst aus, und NUR an direkte Anfragen aus dem
Heimnetz. (Der Grund war am 13.10.2026 der lesbare Plus-Code im Paket;
seit dem 03.11.2026 ist alles frei, die Quelle bleibt, weil sie
funktioniert und die Heimnetz-Adresse ohnehin niemanden draussen angeht.)

Gefuellt wird der Ordner `/data/paketquelle/` vom Entwicklerrechner aus
(`scripts/paketquelle.sh` nach `spk/build.sh`): das neueste Paket,
`index.json`, zwei Symbole. Sonst nichts.

Wer darf: Die Anfrage muss von einer privaten oder Loopback-Adresse kommen
und darf KEINEN Weiterleitungs-Kopf tragen. Alles, was ueber den
Reverse-Proxy von aussen kommt (mpd.<domain>), traegt X-Forwarded-For bzw.
X-Real-IP — und bekommt 404, als gaebe es die Quelle nicht. Eine direkte
Verbindung aus dem Internet auf den Port haette eine oeffentliche Adresse.

Der Router geht in den oeffentlichen Export; privat bleibt nur
scripts/paketquelle.sh, das die Adresse der eigenen NAS kennt.
"""

import ipaddress
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

import config

router = APIRouter()

# Ausdruecklich die Heimnetz-Bereiche, nicht `ip.is_private`: das zaehlt
# auch Dokumentations- und Testnetze (203.0.113.0/24, 198.18.0.0/15) mit —
# im Test vom 13.10.2026 aufgefallen.
_HEIMNETZ = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "::1/128", "fc00::/7"))
_NAME_RE = re.compile(r"^(index\.json|icon_(72|256)\.png|MPD-[0-9.]+-[0-9]+\.spk)$")
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")


def quelle_dir() -> Path:
    return Path(config.USERS_JSON_PATH).parent / "paketquelle"


def _nur_heimnetz(request: Request) -> None:
    if any(h in request.headers for h in _PROXY_HEADERS):
        raise HTTPException(404)
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise HTTPException(404)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if not any(ip in net for net in _HEIMNETZ if net.version == ip.version):
        raise HTTPException(404)


def _datei(request: Request, name: str) -> FileResponse:
    _nur_heimnetz(request)
    if not _NAME_RE.match(name):
        raise HTTPException(404)
    p = quelle_dir() / name
    if not p.is_file():
        raise HTTPException(404)
    media = {"json": "application/json", "png": "image/png"}.get(
        name.rsplit(".", 1)[-1], "application/octet-stream")
    return FileResponse(p, media_type=media, headers={"Cache-Control": "no-store"})


# DSM fragt die Quelle je nach Version per GET oder POST ab (spkrepo kennt
# beides); GitHub Pages bei webtrees beantwortet nur GET und funktioniert —
# POST schadet trotzdem nicht.
@router.get("/paketquelle/index.json")
@router.post("/paketquelle/index.json")
async def index(request: Request):
    return _datei(request, "index.json")


@router.get("/paketquelle/{name}")
async def datei(request: Request, name: str):
    return _datei(request, name)
