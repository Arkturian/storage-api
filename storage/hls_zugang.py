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
  * reference whose original was deleted
    or left the allowed roots             → 403 (Projekt 67 / I7); one renamed
                                            inside its Drive view is followed (#6443)

A reference whose original changed is served, and brought in line after the
response (new checksum, HLS queued again from the checked file).

The token sits in the path (`…/hs/<token>/media/<tenant>/<dir>/…`, see
signing.sign_hls), so relative references inside the playlists inherit it.
Which objects use a directory: the one whose object_key stem is `<dir>` or
`<dir>` minus `_transcoded` (transcoding_helper; unique per tenant, measured
10.12.2026), plus any whose hls_url points at it (video replace). The mapping
is cached briefly; the objects themselves are read on every request, so
making a video private takes effect at once.

Output side: url_fuer() turns the stored hls_url into the signed form for
private objects. storage-api itself never serves HLS files; an instance
without an nginx HLS location (the customer instances, 10.12.2026) serves no
stream at all, signed or not. An nginx that serves HLS must carry the
auth_request blocks from docs/INSTANZ.md.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from database import get_db
from models import StorageObject
from storage import grant_restrict, link_sitzung, references, signing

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


def ist_privat(obj) -> bool:
    return (not grant_restrict.plainly_public(obj)) or bool(getattr(obj, "encrypted", False))


def _tenant_of(obj) -> str:
    md = obj.metadata_json if isinstance(getattr(obj, "metadata_json", None), dict) else {}
    return obj.tenant_id or md.get("tenant_id") or "arkturian"


def _objekt_ids(db: Session, tenant: str, verzeichnis: str) -> Tuple[int, ...]:
    """Every object that uses this HLS directory: the one whose object_key stem
    names it, and every one whose hls_url points at it. A video replaced
    in place (video-replace-<id>) hands its HLS to the original: the public
    original then plays the replacement copy's directory (102893/102943, the
    only such case at the Kern on 10.12.2026)."""
    key = (tenant, verzeichnis)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[1] > now:
            return hit[0]
    stems = {verzeichnis}
    if verzeichnis.endswith(_SUFFIX) and len(verzeichnis) > len(_SUFFIX):
        stems.add(verzeichnis[: -len(_SUFFIX)])
    ids = set()
    for stem in stems:
        rows = (db.query(StorageObject)
                .filter(StorageObject.object_key.startswith(stem + ".", autoescape=True))
                .all())
        ids |= {o.id for o in rows if Path(o.object_key).stem == stem and _tenant_of(o) == tenant}
    suffix = f"/media/{tenant}/{verzeichnis}/master.m3u8"
    ids |= {o.id for o in db.query(StorageObject.id)
            .filter(StorageObject.hls_url.endswith(suffix, autoescape=True))}
    result = tuple(sorted(ids))
    if result:   # a directory still being transcoded must not stay "unknown" for a minute
        with _cache_lock:
            if len(_cache) > 5000:
                _cache.clear()
            _cache[key] = (result, now + _CACHE_SEKUNDEN)
    return result


def _bedienbar(obj, geaendert: Optional[list] = None) -> bool:
    """Same gate as every read path (_check_presence_and_privacy): tombstoned,
    expired and abuse-blocked objects are not served, signed or not; an
    encrypted object never has a plaintext HLS. A reference whose file was
    deleted, or left the allowed roots, is not served either (Projekt 67 / I7);
    one whose file changed is noted in `geaendert` as
    (id, (mtime_ns, size, path))."""
    from storage.routes import _ist_abgelaufen
    if (obj.tombstoned_at is not None or _ist_abgelaufen(obj)
            or getattr(obj, "abuse_status", None) == "hit" or getattr(obj, "encrypted", False)):
        return False
    src = references.source_for_stream(obj)
    if src.blocked:
        return False
    if src.changed and geaendert is not None and src.path is not None:
        try:
            st = src.path.stat()
            geaendert.append((obj.id, (st.st_mtime_ns, st.st_size, str(src.path))))
        except OSError:
            pass  # gone between the two stats: the next request sees it as missing
    return True


def entscheiden(db: Session, uri: str, now: Optional[float] = None,
                geaendert: Optional[list] = None) -> Tuple[int, str]:
    """(status, reason) for one nginx subrequest. 200 serves, 403 refuses.
    References whose file changed are appended to `geaendert`."""
    m = PFAD_RE.search(uri or "")
    if not m or ".." in uri or "%" in uri:
        return 403, "pfad"
    ids = _objekt_ids(db, m["tenant"], m["dir"])
    objs = db.query(StorageObject).filter(StorageObject.id.in_(ids)).all() if ids else []
    if not objs:
        return 403, "unbekannt"
    live = [o for o in objs if _bedienbar(o, geaendert)]
    if not live:
        return 403, "gesperrt"
    tok = m["tok"]
    if tok is not None:
        v = signing.verify_hls(tok, now=now)
        if v is None or v["id"] not in {o.id for o in live}:
            return 403, "signatur"
        if v["s"] and link_sitzung.beendet(db, v["s"], now=now):
            return 403, "sitzung"
        return 200, "signiert"
    # Unsigned: open as soon as one user of the directory is plainly public —
    # it publishes these bytes anyway.
    if any(not ist_privat(o) for o in live):
        return 200, "oeffentlich"
    return 403, "privat"


def url_fuer(obj, url: Optional[str], sitzung: Optional[str] = None,
             now: Optional[float] = None) -> Optional[str]:
    """The HLS URL to hand out for obj: unchanged for public objects; for
    private ones the signed path, or None if signing is not configured or the
    stored URL has no recognisable /media/<tenant>/<dir>/master.m3u8 tail —
    never the lasting unsigned path (#3029)."""
    if not url:
        return url
    if not ist_privat(obj):
        return url
    if not signing.is_configured():
        return None
    m = re.search(r"/media/[^/]+/[^/]+/master\.m3u8$", url)
    if not m:
        return None
    tok = signing.sign_hls(obj.id, now=now, sitzung=sitzung)
    return f"{url[: m.start()]}/hs/{tok}{url[m.start():]}"


@router.get("/hls-zugang", include_in_schema=False)
def hls_zugang(request: Request, db: Session = Depends(get_db)):
    """nginx auth_request target. Reads X-Original-URI ($uri); never a body.
    A reference whose file changed is brought in line after the response
    (new checksum, new HLS); the request itself never hashes."""
    geaendert: list = []
    status, grund = entscheiden(db, request.headers.get("x-original-uri", ""), geaendert=geaendert)
    tasks = BackgroundTasks()
    for obj_id, state in geaendert:
        tasks.add_task(references.refresh_after_stream, obj_id, state)
    return Response(status_code=status, headers={"X-HLS-Zugang": grund},
                    background=tasks if geaendert else None)
