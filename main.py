"""
Storage API - Media Storage & AI Analysis Service

Handles:
- Object Storage (files, images, videos)
- Media Transformation (resize, format conversion)
- AI Analysis (Gemini Vision API)
- Knowledge Graph (embeddings, similarity search)
- Multi-Tenancy (tenant isolation)
"""

# Configure logging FIRST - before any other imports
import logging
import sys

# Configure root logger to output to stderr (captured by gunicorn error log)
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stderr)]
)

# Also configure uvicorn loggers
logging.getLogger("uvicorn.error").setLevel(logging.DEBUG)
logging.getLogger("uvicorn.access").setLevel(logging.INFO)

from storage.log_redaction import install_access_log_redaction
install_access_log_redaction()

import os
import re
from typing import Optional
from fastapi import FastAPI, Request, Response
from storage import cors as _cors
from storage import routes as storage_routes
from tenancy import routes as tenant_routes
from admin import routes as admin_routes
from database import connect_db, disconnect_db, SessionLocal
from config import settings
from models import StorageObject

app = FastAPI(
    title="Storage API",
    version="1.0.0",
    description="Media storage and AI analysis service with multi-tenancy support"
)


# #3230: any code path that touches an encrypted object's plaintext fails
# closed with a clear code instead of a 500 (or worse, processing ciphertext).
from storage.encryption import EncryptionError as _EncryptionError  # noqa: E402


@app.exception_handler(_EncryptionError)
async def _encryption_error_handler(request: Request, exc: _EncryptionError):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=exc.status, content={"detail": {"error": str(exc), "code": exc.code}})

# Database lifecycle events
@app.on_event("startup")
async def startup():
    # A silent fallback is worse than a missing key: if API_KEY is unset we run
    # on config.py's hardcoded default, which is publicly known (it shipped in a
    # browser bundle, 2026-07-30). After a rotation, a lost .env or a fresh host
    # would revert to it WITHOUT any error — and everyone would believe the
    # rotation still held. So say it loudly on every start instead. The value is
    # never logged; only the fact that it is the known default.
    try:
        from config import settings as _s
        from storage.public_default import is_public_default as _is_pub
        if _is_pub(_s.API_KEY):
            import logging as _lg
            _lg.getLogger("uvicorn.error").critical(
                "SECURITY: API_KEY is unset — running on the PUBLIC hardcoded default. "
                "Confidential objects (metadata_json.private_media) are therefore denied "
                "to the master key. Set API_KEY in the service environment to restore "
                "normal owner/admin access."
            )
            print("🔴 SECURITY: master API_KEY is the public hardcoded default — set API_KEY in the env", flush=True)
        # #4009: ja/nein on every start, so each instance can be checked from its
        # journal (X-Caller-Tenant is never believed from the public default).
        print(f"MASTER_PUBLIC_DEFAULT={'ja' if _is_pub(_s.API_KEY) else 'nein'}", flush=True)
        # Same class, different variable: DEFAULT_TENANT_ID falls back to the
        # OPERATOR's tenant name. On a customer instance that never sets it,
        # every keyless request silently resolves to "arkturian" — Cloud found
        # this on David's instance, where kg_health reported the collection
        # tenant_arkturian_knowledge instead of the customer's own (Steward #35).
        # Nothing errors; the store is simply empty and the name looks plausible.
        # Deliberately NOT fail-closed: oneal runs without the variable today and
        # resolves its tenant through API keys, so refusing to start would take
        # out a working instance to fix a latent one. Loud instead of silent.
        if not os.getenv("DEFAULT_TENANT_ID"):
            import logging as _lg2
            _lg2.getLogger("uvicorn.error").warning(
                "TENANCY: DEFAULT_TENANT_ID is unset — keyless requests resolve to "
                "the operator tenant 'arkturian'. On a customer instance set it to "
                "that customer's tenant id."
            )
            print("🟡 TENANCY: DEFAULT_TENANT_ID unset — keyless requests resolve to 'arkturian'", flush=True)
    except Exception:
        pass
    await connect_db()
    # #3329 (c): catch up abuse checks that found no verdict (fail-closed).
    try:
        import asyncio as _aio
        from storage import abuse_check as _abuse_chk
        _aio.get_event_loop().create_task(_abuse_chk.retry_loop())
    except Exception as _e:
        print(f"⚠️ abuse retry loop not started: {_e}", flush=True)
    # Idempotent schema migration (no Alembic): add the tombstoned_at column for
    # two-phase / cascade delete if it doesn't exist yet. SQLite ALTER ADD COLUMN.
    try:
        from database import engine
        from sqlalchemy import text as _sql_text
        with engine.connect() as _conn:
            _cols = [row[1] for row in _conn.execute(_sql_text("PRAGMA table_info(storage_objects)")).fetchall()]
            # tenant_api_keys columns: database.migrate_tenant_api_keys, which
            # connect_db() runs before the tenant bootstrap.
            if "tombstoned_at" not in _cols:
                _conn.execute(_sql_text("ALTER TABLE storage_objects ADD COLUMN tombstoned_at DATETIME"))
                _conn.commit()
                print("✅ migration: added storage_objects.tombstoned_at")
            if "ai_quality_score" not in _cols:
                _conn.execute(_sql_text("ALTER TABLE storage_objects ADD COLUMN ai_quality_score INTEGER"))
                _conn.commit()
                print("✅ migration: added storage_objects.ai_quality_score")
            if "audio_transcript" not in _cols:
                _conn.execute(_sql_text("ALTER TABLE storage_objects ADD COLUMN audio_transcript TEXT"))
                _conn.commit()
                print("✅ migration: added storage_objects.audio_transcript")
            # Performance: index the default /storage/list sort column. Without it
            # ORDER BY created_at DESC on a large table is a full scan + temp-btree
            # sort (~10s on 30k rows) — that was the admin-panel cold-load "warmup".
            _conn.execute(_sql_text(
                "CREATE INDEX IF NOT EXISTS ix_storage_objects_created_at ON storage_objects(created_at)"
            ))
            _conn.commit()
    except Exception as _mig_exc:
        print(f"⚠️ schema migration check failed: {_mig_exc}")

@app.on_event("shutdown")
async def shutdown():
    await disconnect_db()

# CORS (#4899): storage.cors_ursprunge from the Config-API, else CORS_ORIGINS
_CORS = _cors.standard_pruefung()
app.add_middleware(
    _cors.UrsprungsCORSMiddleware,
    pruefung=_CORS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Length",
        "Content-Range",
        "Content-Disposition",
        "X-HLS-URL",
        "X-Transcoding-Status",
        "X-Mime-Type",
        "X-Transcoded-Size",
    ],
)

_MEDIA_ID_RE = re.compile(r"^/storage/media/(\d+)/?$")
_EXPOSE_HEADERS = "Content-Length, Content-Range, Content-Disposition, X-HLS-URL, X-Transcoding-Status, X-Mime-Type, X-Transcoded-Size"

# Query params that change the served representation. For HEAD requests carrying
# any of these, the raw source file_size_bytes/mime is NOT the truth — reporting
# it is the "HEAD lies" bug (issue #61). GLB transforms get the real cached size
# via X-Transcoded-Size; image transforms get X-Transcoding-Status=dynamic.
_GLB_HEAD_PARAMS = ("decimate", "texture_format", "texture_quality", "texture_max_size", "mesh_compression", "output", "preset")
_IMG_HEAD_PARAMS = ("variant", "width", "height", "format", "quality", "aspect_ratio", "trim", "display_for")


def _apply_cors_for_head(headers: dict, request: Request) -> dict:
    """
    Manually attach CORS response headers because our HEAD-intercept middleware
    runs OUTER of CORSMiddleware in Starlette's stack — returning a Response
    here bypasses CORSMiddleware's send-wrap, so it never sees the response
    to inject Access-Control-Expose-Headers / Allow-Origin. We mirror the
    behavior here for HEAD /storage/media/{id} only.
    """
    origin = request.headers.get("origin")
    if origin:
        if _CORS.erlaubt(origin):
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
            headers["Access-Control-Allow-Credentials"] = "true"
    headers["Access-Control-Expose-Headers"] = _EXPOSE_HEADERS
    return headers


# A key narrowed by sign_scopes (Post 5764) or flagged sign_only (#3627) is a
# signing key and nothing else. Without this gate it would still authenticate
# as its tenant user ({tenant}@api) on every other route — upload, list,
# replace, delete — so "may sign" would quietly mean much more. One choke point
# for all routes, because every route reads the key from the X-API-KEY header.
_SIGN_ONLY_ROUTE = ("POST", "/storage/sign")
# 7038/I3: a signing key also ends the sessions its links are bound to.
_SIGN_ONLY_ROUTES = frozenset({_SIGN_ONLY_ROUTE, ("POST", "/storage/sign/sitzung-ende")})


def _key_limits(api_key: str):
    """(is_sign_only, route_profile) of an active tenant key, else None."""
    from database import get_db
    from models import TenantAPIKey
    # Same session source as the routes (honours dependency overrides), and
    # closed before call_next: never hold a pool connection across it (#2315).
    gen = app.dependency_overrides.get(get_db, get_db)()
    db = next(gen)
    try:
        row = (
            db.query(TenantAPIKey)
            .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True))
            .first()
        )
        return None if row is None else (row.is_sign_only, row.route_profile)
    finally:
        gen.close()


def _is_sign_only_key(api_key: str) -> bool:
    limits = _key_limits(api_key)
    return limits is not None and limits[0]


async def sign_only_keys(request: Request, call_next):
    """Outermost gate for keys limited to a list of routes (#3627, #3631)."""
    key = (request.headers.get("x-api-key") or "").strip()
    limits = _key_limits(key) if key else None
    if limits is not None:
        from fastapi.responses import JSONResponse
        from storage.route_profiles import route_allowed
        # scope["path"] is what the router matches; request.url is rebuilt from
        # the client's Host header and must not decide an access rule.
        route = (request.method, request.scope["path"])
        sign_only, profile = limits
        if sign_only and route not in _SIGN_ONLY_ROUTES:
            return JSONResponse(
                status_code=403,
                content={"detail": {"error": "this key may only call POST /storage/sign and /storage/sign/sitzung-ende", "code": "sign_only_key"}},
            )
        if profile is not None and not route_allowed(profile, *route):
            return JSONResponse(
                status_code=403,
                content={"detail": {"error": "route not in this key's profile", "code": "route_profile_denied"}},
            )
        from storage.route_profiles import ON_BEHALF_REQUIRED
        if profile in ON_BEHALF_REQUIRED and not (request.headers.get("x-on-behalf-of") or "").strip():
            # #4821: portal-dienst acts only for a person, never as its own account.
            return JSONResponse(
                status_code=403,
                content={"detail": {"error": "this key acts only on behalf of a person", "code": "on_behalf_required"}},
            )
    return await call_next(request)


@app.middleware("http")
async def storage_media_head_headers(request: Request, call_next):
    """
    For HEAD /storage/media/{id} requests, return a body-less response with
    X-Mime-Type, X-Transcoding-Status, X-HLS-URL headers so HLS-aware
    frontends can pick HLS vs progressive MP4 without a second round-trip.

    Bypasses FastAPI's Starlette auto-HEAD handler which strips custom
    headers from FileResponse. Runs before any route handler.
    """
    if request.method == "HEAD":
        m = _MEDIA_ID_RE.match(request.url.path)
        if m:
            object_id = int(m.group(1))
            # Signed link (POST /storage/sign): GET honoured the signature from
            # the start, HEAD did not — and the portal probes with HEAD before
            # it shows an image, so signed private media never appeared
            # (3DNerd, 2026-10-09). Same rule as GET: any of the three params
            # present means the caller relies on it, so a wrong or expired one
            # is a hard 403; a valid one lifts the two owner checks below and
            # nothing else (the safety verdict still answers 451). Checked before
            # the lookup, so a wrong signature answers 403 whether the number
            # exists or not.
            _qp_sig = request.query_params
            _head_signed = False
            if _qp_sig.get("exp") or _qp_sig.get("kid") or _qp_sig.get("sig") or _qp_sig.get("s"):
                from storage import signing as _signing
                try:
                    _exp = int(_qp_sig.get("exp") or "")
                except ValueError:
                    _exp = None
                _s = _qp_sig.get("s") or None
                if not _signing.verify(object_id, _exp, _qp_sig.get("kid"), _qp_sig.get("sig"), sitzung=_s):
                    return Response(status_code=403, headers=_apply_cors_for_head({}, request))
                if _s:
                    # 7038/I3: a link of an ended session, as on GET.
                    from storage import link_sitzung as _link_sitzung
                    _db_s = SessionLocal()
                    try:
                        _ended = _link_sitzung.beendet(_db_s, _s)
                    finally:
                        _db_s.close()
                    if _ended:
                        return Response(status_code=403, headers=_apply_cors_for_head({}, request))
                _head_signed = True
            db = SessionLocal()
            try:
                obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
            finally:
                db.close()
            # #5748: without key and signature a missing number answers like a
            # hidden one (403), as tombstoned and expired ones below; the portal
            # fetches a signature only after a 403 (cloud-v2 medienSignatur.ts).
            _anonym = not _head_signed and not request.headers.get("x-api-key")
            if not obj:
                return Response(status_code=403 if _anonym else 404, headers=_apply_cors_for_head({}, request))
            # #3030: narrowed to one grant scope, a non-public row needs its grant.
            from storage import grant_restrict as _gr
            if _gr.current_scope() and not _head_signed:
                _db_gr = SessionLocal()
                try:
                    _gr_ok = _gr.allowed(obj, _db_gr)
                finally:
                    _db_gr.close()
                if not _gr_ok:
                    return Response(status_code=404, headers=_apply_cors_for_head({}, request))
            # #3029: tombstoned or expired is gone, as on GET — HEAD used to
            # confirm existence, size and type of both.
            from storage.routes import _ist_abgelaufen as _expired
            if getattr(obj, "tombstoned_at", None) is not None or _expired(obj):
                return Response(status_code=403 if _anonym else 404, headers=_apply_cors_for_head({}, request))

            # Safety quarantine — mirror /storage/media GET behavior.
            # We don't have a current_user in middleware (auth happens in
            # the route handler), so HEAD from anonymous origins always
            # gets the public-only quarantine policy. Owner/admin clients
            # can still GET (auth via X-API-KEY in the route handler) and
            # will see the actual file.
            # Per-object opt-in privacy (Issue #420) — middleware has no
            # current_user, so HEAD on a private_media object is always 403.
            _md_priv = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
            if _md_priv.get("private_media") and not _head_signed:
                return Response(status_code=403, headers=_apply_cors_for_head({}, request))
            # Issue #1645: a non-public object must not leak through HEAD either.
            # The GET route got its access check, but this middleware answers
            # FIRST and would still have confirmed existence, size and MIME of
            # any object to an anonymous caller — enough to enumerate a store
            # with sequential IDs. Middleware has no current_user (auth runs in
            # the route), so the only safe answer here is the anonymous one:
            # public passes, everything else is denied. Owners and admins still
            # reach the object through GET, which does know who is asking.
            if not obj.is_public and not _head_signed:
                return Response(status_code=403, headers=_apply_cors_for_head({}, request))

            # #3230: an encrypted object answers HEAD only for a valid, short
            # signed link, with the plaintext size and no derived variants. The
            # name stays out of HEAD (it would cost a KMS call per probe).
            if getattr(obj, "encrypted", False):
                from fastapi import HTTPException as _HE
                from storage import encrypted_io as _eio
                if request.scope.get("storage_named_alias"):
                    return Response(status_code=409, headers=_apply_cors_for_head({}, request))
                try:
                    _eio.check_signed_ttl(_exp if _head_signed else None)
                    _eio.reject_transforms(request.query_params.get("variant"),
                                           {k: request.query_params.get(k) for k in _eio.TRANSFORM_PARAMS})
                except _HE as _he:
                    return Response(status_code=_he.status_code, headers=_apply_cors_for_head({}, request))
                _enc_headers = _apply_cors_for_head({
                    "Content-Type": obj.mime_type or "application/octet-stream",
                    "Content-Length": str(int(obj.plain_size or 0)),
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "private, no-store",
                    "ETag": _eio.etag_for(obj),
                    "X-Encrypted": "1",
                    "Content-Disposition": storage_routes.content_disposition("inline", f"objekt-{object_id}", object_id),
                }, request)
                return Response(status_code=200, headers=_enc_headers)

            danger = obj.ai_danger_potential or 0
            threshold = int(os.getenv("QUARANTINE_DANGER_THRESHOLD", "7"))
            is_unsafe_blocked = (obj.ai_safety_rating == "unsafe" and danger >= threshold)
            is_pending_public = (obj.is_public and obj.ai_safety_status in ("pending", "processing", "failed"))
            if is_unsafe_blocked or is_pending_public:
                quarantine_headers = _apply_cors_for_head({}, request)
                quarantine_headers["Cache-Control"] = "no-store"
                if obj.ai_safety_status:
                    quarantine_headers["X-Transcoding-Status"] = obj.ai_safety_status
                return Response(status_code=451, headers=quarantine_headers)

            # Issue #61: for representation-changing requests, the raw source
            # size/mime is not what GET returns. Report the real transcoded size
            # for cached GLB variants (X-Transcoded-Size); never report the
            # misleading raw Content-Length for an uncached/parametrized variant.
            qp = request.query_params

            # HEAD must answer like GET minus the body (RFC 9110). This middleware
            # bypasses the route handler, so the caching headers set there were
            # absent here — a client probing with `curl -I` saw no Cache-Control
            # and reasonably concluded the fix had not landed (Tscheppaschlucht,
            # 2026-08-05). Same rule as the handler: a matching ?v=<checksum>
            # makes the URL content-addressed, so the answer is immutable;
            # without it the id alone can serve new bytes after a replace.
            _v = (qp.get("v") or "").strip()
            _head_cache = (
                "public, max-age=31536000, immutable"
                if (_v and obj.checksum and _v == obj.checksum)
                else "public, max-age=3600"
            )
            # Mirror GET: a non-public object is never cacheable by URL.
            if (not obj.is_public) or _md_priv.get("private_media"):
                _head_cache = "private, no-store"

            # ?download=1 → Content-Disposition: attachment (mirror GET's download
            # param) so HEAD advertises the same download intent + filename.
            # Same helper as the GET route, so HEAD and GET name the file alike.
            _dl_cd = storage_routes.content_disposition(
                "attachment"
                if (qp.get("download") or "").strip().lower() in ("1", "true", "yes", "on")
                else "inline",
                obj.original_filename,
                object_id,
            )

            # Audio transcode (?format=mp3|wav|...): report the target audio mime
            # (and, for a cached derivative, its exact size) so HEAD doesn't lie
            # with the raw source mime — the audio analogue of the GLB path below.
            audio_fmt = (qp.get("format") or "").lower()
            if audio_fmt in storage_routes._AUDIO_FORMAT_SPEC:
                src_mime = (obj.mime_type or "").lower()
                if not (src_mime.startswith("audio/") or src_mime.startswith("video/")):
                    # GET returns 415 for an audio format on a non-audio/video
                    # object; HEAD advertises the same rather than a bogus 200.
                    return Response(status_code=415, headers=_apply_cors_for_head({}, request))

                aheaders = {"Content-Disposition": _dl_cd}
                # Normalize bitrate exactly as the GET handler does, so the cache
                # key matches; a malformed bitrate (GET would 400) → treat as unset.
                raw_br = (qp.get("bitrate") or "").strip().lower()
                norm_br = raw_br if re.fullmatch(r"\d{2,7}k?", raw_br) else None
                _sr = qp.get("sample_rate")
                _ac = qp.get("channels")
                out_mime = None
                try:
                    resolved = storage_routes._audio_cache_path_for(
                        obj, audio_fmt,
                        bitrate=norm_br,
                        sample_rate=int(_sr) if _sr else None,
                        channels=int(_ac) if _ac else None,
                    )
                except Exception:
                    resolved = None
                if resolved:
                    cache_path, out_mime, _ext = resolved
                    if cache_path.exists():
                        sz = cache_path.stat().st_size
                        aheaders["X-Transcoded-Size"] = str(sz)
                        aheaders["Content-Length"] = str(sz)
                        aheaders["Accept-Ranges"] = "bytes"
                        aheaders["X-Transcoding-Status"] = "hit"
                    else:
                        aheaders["X-Transcoding-Status"] = "miss"
                if out_mime:
                    aheaders["X-Mime-Type"] = out_mime
                aheaders.setdefault("Cache-Control", _head_cache)
                _apply_cors_for_head(aheaders, request)
                return Response(
                    status_code=200,
                    media_type=(out_mime or obj.mime_type or "application/octet-stream"),
                    headers=aheaders,
                )

            has_glb = any(k in qp for k in _GLB_HEAD_PARAMS)
            has_img = any(k in qp for k in _IMG_HEAD_PARAMS)
            if has_glb or has_img:
                vheaders = {"Content-Disposition": _dl_cd}
                status = "dynamic"
                transcoded_size = None
                out_mime = None
                if has_glb:
                    try:
                        _f = lambda x: float(x) if x not in (None, "") else None
                        _i = lambda x: int(x) if x not in (None, "") else None
                        resolved = storage_routes._resolve_glb_params(
                            _f(qp.get("decimate")), qp.get("texture_format"),
                            _i(qp.get("texture_quality")), _i(qp.get("texture_max_size")),
                            qp.get("mesh_compression"), qp.get("output"), qp.get("preset"),
                        )
                        pv = storage_routes._get_threed_pipeline_version(
                            os.getenv("THREED_API_URL", "http://127.0.0.1:8065")
                        )
                        cache_path = storage_routes._glb_cache_path_for(obj, resolved, pv)
                        out_mime = "application/zip" if resolved["output"] == "zip" else "model/gltf-binary"
                        if cache_path.exists():
                            transcoded_size = cache_path.stat().st_size
                            status = "hit"
                        else:
                            status = "miss"
                    except Exception:
                        status = "dynamic"
                vheaders["X-Transcoding-Status"] = status
                if out_mime:
                    vheaders["X-Mime-Type"] = out_mime
                if transcoded_size is not None:
                    vheaders["X-Transcoded-Size"] = str(transcoded_size)
                    vheaders["Content-Length"] = str(transcoded_size)
                    vheaders["Accept-Ranges"] = "bytes"
                vheaders.setdefault("Cache-Control", _head_cache)
                _apply_cors_for_head(vheaders, request)
                return Response(
                    status_code=200,
                    media_type=(out_mime or obj.mime_type or "application/octet-stream"),
                    headers=vheaders,
                )

            headers = {"Content-Disposition": _dl_cd, "Accept-Ranges": "bytes"}
            if obj.mime_type:
                headers["X-Mime-Type"] = obj.mime_type
            if obj.transcoding_status:
                headers["X-Transcoding-Status"] = obj.transcoding_status
            # #3029: no permanent HLS capability on a signed read of a private object;
            # #6125: such a read gets the signed HLS path (4 h) instead.
            if obj.hls_url and obj.transcoding_status == "completed":
                from storage import hls_zugang as _hls_zugang
                _hls_x = _hls_zugang.url_fuer(obj, obj.hls_url, sitzung=_s if _head_signed else None)
                if _hls_x:
                    headers["X-HLS-URL"] = _hls_x
            from storage import webseiten as _webseiten
            _groesse = _webseiten.ausgelieferte_groesse(obj) if _webseiten.ist_webseite(obj) else obj.file_size_bytes
            if _groesse:
                headers["Content-Length"] = str(_groesse)
            headers.setdefault("Cache-Control", _head_cache)
            _apply_cors_for_head(headers, request)
            return Response(
                status_code=200,
                media_type=(obj.mime_type or "application/octet-stream"),
                headers=headers,
            )
    return await call_next(request)


# Include routers
# Projekt 67 / I7: before the generic storage routes, so no catch-all path wins.
from storage import referenz_wurzeln as _referenz_wurzeln  # noqa: E402
app.include_router(_referenz_wurzeln.router, prefix="/storage", tags=["Storage"])
app.include_router(storage_routes.router, prefix="/storage", tags=["Storage"])
from storage import share_links as _share_links  # noqa: E402  #3329
app.include_router(_share_links.router, prefix="/storage", tags=["Storage"])
from storage import abuse_review as _abuse_review  # noqa: E402  #3346
app.include_router(_abuse_review.router, prefix="/storage", tags=["Storage"])
from storage import hls_zugang as _hls_zugang_mod  # noqa: E402  #6125
app.include_router(_hls_zugang_mod.router, prefix="/storage", tags=["Storage"])
# Include tenant routes (router already has '/tenants' prefix)
app.include_router(tenant_routes.router, tags=["Tenancy"])
app.include_router(admin_routes.router, prefix="/admin", tags=["Admin"])

@app.get("/")
def root():
    return {
        "service": "storage-api",
        "version": "1.0.0",
        "description": "Media storage and AI analysis service"
    }

# #3508: the running commit, read once at start (see startup_commit.py).
from pathlib import Path as _Path  # noqa: E402
from startup_commit import read_startup_commit as _read_startup_commit  # noqa: E402

STARTUP_COMMIT = _read_startup_commit(_Path(__file__).resolve().parent)


@app.get("/health")
def health():
    # 6701/N2: encryption_ready is the only fact about encryption shown here, a
    # boolean (Config measures storage_kms: bereit from it). No backend, key id
    # or credential detail, and no KMS call: health stays cheap.
    from storage.encryption import load_config as _load_encryption_config
    return {"status": "healthy", "service": "storage-api", "commit": STARTUP_COMMIT,
            "encryption_ready": _load_encryption_config().serving,
            # #7000: whether AI tasks are queued here at all (STORAGE_KI_ARBEITER)
            "ki_arbeiter": bool(settings.STORAGE_KI_ARBEITER),
            # #7368: the share host entry /storage/f is installed. The customer run
            # points the files vhost at it only when this is true (Cloud-worker).
            "freigabe_eingang": any(m.cls is _ShareHostEntry for m in app.user_middleware)}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)


# --- Speaking media URLs: /storage/media/{id}/{filename.ext} ---------------
# A bare /storage/media/129748 tells a recipient nothing (Alex, 2026-10-09:
# print data mailed to a print shop). The same object now also answers under
# /storage/media/129748/DIHA_Transparent.pdf. The trailing name is decoration
# only: it is stripped here, before routing, so access checks, variants,
# signatures, Range and HEAD behave exactly as for the bare id. It must carry
# a file extension, which keeps /trim-bounds and /focal untouched.
_MEDIA_NAMED_RE = re.compile(r"^(/storage/media/\d+)/[^/]{1,200}\.[A-Za-z0-9]{1,8}$")


class _MediaFilenameAlias:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            m = _MEDIA_NAMED_RE.match(scope.get("path", ""))
            if m:
                scope = dict(scope)
                scope["path"] = m.group(1)
                scope["raw_path"] = m.group(1).encode()
                scope["storage_named_alias"] = True  # #3230: encrypted objects refuse named URLs
        await self.app(scope, receive, send)


# Added last = outermost, so the HEAD middleware and the router see the bare id.
app.add_middleware(_MediaFilenameAlias)


# --- Share host entry: /storage/f/{id}[/{name}] (#7368) ---------------------
# nginx sends files.<instance>/<id>[/<name>] here instead of /storage/media/<id>.
# Only the name share_url names (or an earlier one) passes; then the request
# continues as /storage/media/<id>, with every access rule of that route
# (signature, private objects, Range, HEAD, variants). Anything else is the
# same 404, so a number alone no longer finds a public object.
_SHARE_ENTRY_RE = re.compile(r"^/storage/f/(\d{1,12})(?:/([^/]{1,200}))?/?$")
_SHARE_ENTRY_404 = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


def _share_entry_ok(object_id: int, name: Optional[str]) -> bool:
    from storage import share_names
    db = SessionLocal()
    try:
        obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
        if obj is None or getattr(obj, "tombstoned_at", None) is not None or getattr(obj, "encrypted", False):
            return False
        return share_names.name_matches(obj, name)
    finally:
        db.close()


class _ShareHostEntry:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            m = _SHARE_ENTRY_RE.match(scope.get("path", ""))
            if m:
                from starlette.concurrency import run_in_threadpool
                from starlette.responses import JSONResponse
                if scope.get("method") not in ("GET", "HEAD") or not await run_in_threadpool(
                        _share_entry_ok, int(m.group(1)), m.group(2)):
                    await JSONResponse({"detail": "Not found"}, status_code=404, headers=_SHARE_ENTRY_404)(scope, receive, send)
                    return
                scope = dict(scope)
                scope["path"] = f"/storage/media/{int(m.group(1))}"
                scope["raw_path"] = scope["path"].encode()
        await self.app(scope, receive, send)


app.add_middleware(_ShareHostEntry)
import storage.share_names  # noqa: E402,F401  #7368: keeps earlier share names on rename

# #2916: sandbox active documents (HTML/SVG/XML/JS) wherever they are served.
from storage.active_content import ActiveContentGuard  # noqa: E402
app.add_middleware(ActiveContentGuard)

# AP 2.6 / #1960: count who still sends the built-in default master key, before
# it loses operator rights. Records peer/UA/path only, never the key.
from storage.default_master_tally import DefaultMasterTally  # noqa: E402
app.add_middleware(DefaultMasterTally)

# #3030: X-Grant-Scope-Restrict narrows a request to one grant scope (MCP
# gateway, per agent). Outermost, so every layer below sees the scope.
from storage.grant_restrict import GrantScopeRestrict  # noqa: E402
app.add_middleware(GrantScopeRestrict)
# #3736: the header only together with a valid key, else one uniform 401
# before any lookup (no existence/grant oracle). Outside GrantScopeRestrict.
from storage.grant_restrict import GrantScopeNeedsKey  # noqa: E402
app.add_middleware(GrantScopeNeedsKey)
from storage.origin_tenant import CallerTenantHeader  # noqa: E402
app.add_middleware(CallerTenantHeader)
from storage.caller_person import CallerPersonHeader  # noqa: E402
app.add_middleware(CallerPersonHeader)  # #4969

# #3627: stays the outermost layer. The HEAD /storage/media answer is a
# middleware of its own; registered inside it, this gate never saw those calls.
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
app.add_middleware(BaseHTTPMiddleware, dispatch=sign_only_keys)
