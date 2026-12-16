"""#4763: AI analysis on request of a gateway caller needs its own right.

The MCP gateway talks to storage-api with one shared key. Whoever reaches a
storage tool through it could ask for `ai_mode=vision|full`, `analyze=true`
or an explicit analysis, and the instance paid for it. A role can only allow
or block whole tools at the gateway, not a single parameter.

The gateway checks the caller's JWT for the right `storage:ki:analyse` and,
if the caller holds it, sends

    X-Caller-Ki-Analyse: 1

storage-api believes the header only from an active key flagged
may_assert_scope (the gateway key) or from the instance's master key.

Rule: a request narrowed by X-Grant-Scope-Restrict (a gateway caller that is
not the superadmin) that asks for paid AI analysis without a believed header
gets 403 `ki_analyse_recht_fehlt` before anything is stored or queued.
Requests without the restriction (a service with its own key, the master key,
the superadmin through the gateway) are judged as before.

Only `none` is free. `safety` was free at first, but it is a safety-only
check for images alone: for video, audio and text the pipeline runs the full
analysis (process_video_analysis / process_text_analysis plus embedding),
Cloud-Security 02.12.2026, M2. The gateway turns safety into none only on the
TICKET and CHUNK paths of assets_upload; the plain base64 path passes it on.
Any other value of ai_mode counts as paid (fail closed).
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

HEADER = "x-caller-ki-analyse"
RECHT = "storage:ki:analyse"
FREIE_MODI = frozenset({"", "none"})


def modus_kostet(ai_mode: Optional[str]) -> bool:
    """True when this ai_mode asks for paid analysis (vision, full, unknown)."""
    return (ai_mode or "") not in FREIE_MODI


def _kopf_geglaubt(request, db) -> bool:
    """The header is set to 1 and the presenting key may assert it."""
    if request is None or (request.headers.get(HEADER) or "").strip() != "1":
        return False
    key = (request.headers.get("x-api-key") or "").strip()
    if not key:
        return False
    from storage.origin_tenant import _is_master

    if _is_master(key):
        return True
    if db is None:
        return False
    from models import TenantAPIKey

    row = (db.query(TenantAPIKey)
           .filter(TenantAPIKey.api_key == key, TenantAPIKey.is_active.is_(True))
           .one_or_none())
    return row is not None and bool(getattr(row, "may_assert_scope", False))


def pruefen(request, db, *, verlangt: bool) -> None:
    """Raise 403 when a narrowed gateway caller asks for paid AI without the right."""
    if not verlangt:
        return
    from config import settings
    if not settings.STORAGE_KI_ARBEITER:
        # #7000: refused before anything is stored, the analysis would never run here.
        raise HTTPException(status_code=503, detail={
            "error": "this instance has no AI analysis; upload with ai_mode=none (or analyze=false)",
            "code": "ki_nicht_eingerichtet",
        })
    from storage import grant_restrict

    if not grant_restrict.current_scope():
        return
    if _kopf_geglaubt(request, db):
        return
    raise HTTPException(status_code=403, detail={
        "error": f"AI analysis costs money and needs the right {RECHT}. "
                 "Upload with ai_mode=none (or analyze=false), or ask AuthAPI for the right.",
        "code": "ki_analyse_recht_fehlt",
        "recht": RECHT,
    })
