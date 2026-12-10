"""HLS of private videos only with a signed path (#6125, rest of #3006).

nginx serves playlists and segments straight from the upload directory
(`alias`). Before #6125 it checked nothing, so anyone who knew the HLS path of
a private video could play it, with no expiry. Now nginx asks this endpoint
for every .m3u8/.ts request (`auth_request`) and serves only on 200:

  * directory of a public object          → 200 (as before, unsigned)
  * directory of a private object         → 200 only with a valid path token
                                            for exactly this object
  * unknown, tombstoned, expired, blocked
    or encrypted                          → 403

The token sits in the path (`…/hs/<token>/media/<tenant>/<dir>/…`, see
signing.sign_hls), so relative references inside the playlists inherit it.
Which directory belongs to which object: `<dir>` is the stem of its
object_key, or `<stem>_transcoded` (transcoding_helper). Measured unique per
tenant (10.12.2026, 0 duplicates). The mapping directory → id never changes
and is cached briefly; the object itself is read on every request, so making
a video private takes effect at once.

Output side: url_fuer() turns the stored hls_url into the signed form for
private objects, behind the HLS_SIGNIERT switch (off until the instance's
nginx has the signed location; see docs/INSTANZ.md).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from database import get_db
from models import StorageObject
from storage import grant_restrict, link_sitzung, signing

logger = logging.getLogger(__name__)
router = APIRouter()

# $uri from nginx: already decoded and normalised. Optional signed segment,
# then media/<tenant>/<dir>/<file>.(m3u8|ts), any prefix before (/uploads/storage,
# /svc/storage/uploads/storage, or none on the vod host).
PFAD_RE = re.compile(
    r"(?:^|/)(?:hs/(?P<tok>[^/]+)/)?media/(?P<tenant>[^/]+)/(?P<dir>[^/]+)/"
    r"(?P<rest>(?:[^/]+/)*[^/]+\.(?:m3u8|ts))$")
_SUFFIX = "_transcoded"
_CACHE_SEKUNDEN = 60
_cache: dict = {}
_cache_lock = threading.Lock()


def eingeschaltet() -> bool:
    """HLS_SIGNIERT: hand out signed HLS paths for private objects. Only on
    where nginx has the signed location (#6125); ends with the customer rollout."""
    return os.getenv("HLS_SIGNIERT", "").strip().lower() in ("1", "true", "yes", "on")


def ist_privat(obj) -> bool:
    return (not grant_restrict.plainly_public(obj)) or bool(getattr(obj, "encrypted", False))


def _tenant_of(obj) -> str:
    md = obj.metadata_json if isinstance(getattr(obj, "metadata_json", None), dict) else {}
    return obj.tenant_id or md.get("tenant_id") or "arkturian"


def _objekt_id(db: Session, tenant: str, verzeichnis: str) -> Optional[int]:
    key = (tenant, verzeichnis)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[1] > now:
            return hit[0]
    stems = {verzeichnis}
    if verzeichnis.endswith(_SUFFIX) and len(verzeichnis) > len(_SUFFIX):
        stems.add(verzeichnis[: -len(_SUFFIX)])
    found = []
    for stem in stems:
        prefix = stem + "."
        rows = (db.query(StorageObject)
                .filter(func.substr(StorageObject.object_key, 1, len(prefix)) == prefix)
                .all())
        found += [o for o in rows if Path(o.object_key).stem == stem and _tenant_of(o) == tenant]
    # Two objects for one directory would be a broken store: refuse rather than guess.
    oid = found[0].id if len(found) == 1 else None
    if len(found) > 1:
        logger.warning("hls-zugang: %d objects for one directory (tenant %s)", len(found), tenant)
    with _cache_lock:
        if len(_cache) > 5000:
            _cache.clear()
        _cache[key] = (oid, now + _CACHE_SEKUNDEN)
    return oid


def entscheiden(db: Session, uri: str, now: Optional[float] = None) -> Tuple[int, str]:
    """(status, reason) for one nginx subrequest. 200 serves, 403 refuses."""
    m = PFAD_RE.search(uri or "")
    if not m or ".." in uri or "%" in uri:
        return 403, "pfad"
    oid = _objekt_id(db, m["tenant"], m["dir"])
    obj = db.query(StorageObject).filter(StorageObject.id == oid).first() if oid is not None else None
    if obj is None:
        return 403, "unbekannt"
    # Same gate as every read path (_check_presence_and_privacy): tombstoned,
    # expired and abuse-blocked objects are not served, signed or not.
    from storage.routes import _ist_abgelaufen
    if obj.tombstoned_at is not None or _ist_abgelaufen(obj) or getattr(obj, "abuse_status", None) == "hit":
        return 403, "gesperrt"
    if getattr(obj, "encrypted", False):
        return 403, "verschluesselt"
    tok = m["tok"]
    if tok is not None:
        v = signing.verify_hls(tok, now=now)
        if v is None or v["id"] != obj.id:
            return 403, "signatur"
        if v["s"] and link_sitzung.beendet(db, v["s"], now=now):
            return 403, "sitzung"
        return 200, "signiert"
    if ist_privat(obj):
        return 403, "privat"
    return 200, "oeffentlich"


def url_fuer(obj, url: Optional[str], sitzung: Optional[str] = None,
             now: Optional[float] = None) -> Optional[str]:
    """The HLS URL to hand out for obj: unchanged for public objects and while
    the switch is off; for private ones the signed path, or None if the stored
    URL has no recognisable /media/<tenant>/<dir>/master.m3u8 tail."""
    if not url:
        return url
    if not ist_privat(obj) or not eingeschaltet() or not signing.is_configured():
        return url
    m = re.search(r"/media/[^/]+/[^/]+/master\.m3u8$", url)
    if not m:
        return None
    tok = signing.sign_hls(obj.id, now=now, sitzung=sitzung)
    return f"{url[: m.start()]}/hs/{tok}{url[m.start():]}"


@router.get("/hls-zugang", include_in_schema=False)
def hls_zugang(request: Request, db: Session = Depends(get_db)):
    """nginx auth_request target. Reads X-Original-URI ($uri); never a body."""
    status, grund = entscheiden(db, request.headers.get("x-original-uri", ""))
    return Response(status_code=status, headers={"X-HLS-Zugang": grund})
