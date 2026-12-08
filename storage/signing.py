"""Short-lived signed read links for non-public media (Post 5235).

A renderer (WeasyPrint in markdown-api) fetches images without any identity.
Instead of giving it a key that reads everything, content-api asks
POST /storage/sign for URLs that open exactly the requested objects for a
few minutes. Who may see which image is decided before signing:

  * content-api decides who may export a post;
  * storage-api decides which objects belong to that post (media_grants,
    created only by the owner's real identity or a real admin) and that the
    signing key is enabled for the tenant.

The secret never leaves this process. Verification is stateless: an
HMAC over "<id>:<exp>:<kid>". Revoking every outstanding link means rotating
the active kid (drop the old one from STORAGE_SIGN_SECRETS).

Session-bound links (Projekt 52, 7038/I3): a signer may pass an opaque
session handle. The link then carries `s=<handle>` and the HMAC covers
"<id>:<exp>:<kid>:<handle>". Ending the handle (storage/link_sitzung.py)
stops all of that session's links at once, the rest stays stateless.

Configuration (environment, both required, otherwise signing is off):
  STORAGE_SIGN_SECRETS     JSON object {"<kid>": "<secret>", ...}
  STORAGE_SIGN_ACTIVE_KID  kid used for new signatures
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from typing import Dict, Optional

MAX_TTL_SECONDS = 900
MAX_IDS_PER_REQUEST = 500
# Clock skew allowance on verification only; never extends the issued ttl.
_SKEW_SECONDS = 60

SCOPE_RE = re.compile(r"^[a-z][a-z0-9-]{0,40}:[A-Za-z0-9._-]{1,120}$")
# 7038/I3: opaque session handle of the signer (never a person id in clear).
SITZUNG_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def valid_sitzung(s: Optional[str]) -> bool:
    return isinstance(s, str) and bool(SITZUNG_RE.match(s))


def _secrets() -> Dict[str, str]:
    raw = os.getenv("STORAGE_SIGN_SECRETS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    # A short secret is a configuration error, not a weaker mode.
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and len(v) >= 32}


def active_kid() -> Optional[str]:
    kid = os.getenv("STORAGE_SIGN_ACTIVE_KID", "").strip()
    return kid if kid and kid in _secrets() else None


def is_configured() -> bool:
    return active_kid() is not None


def _mac(secret: str, object_id: int, exp: int, kid: str, sitzung: Optional[str] = None) -> str:
    msg = f"{int(object_id)}:{int(exp)}:{kid}"
    if sitzung is not None:
        msg += f":{sitzung}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def sign(object_id: int, ttl: int, now: Optional[float] = None,
         sitzung: Optional[str] = None) -> Dict[str, object]:
    """Return {exp, kid, sig} for one object, plus {s} when session-bound.
    Caller checked ttl bounds and the handle (valid_sitzung)."""
    kid = active_kid()
    if kid is None:
        raise RuntimeError("signing not configured")
    if sitzung is not None and not valid_sitzung(sitzung):
        raise ValueError("invalid session handle")
    issued = int(now if now is not None else time.time())
    exp = issued + int(ttl)
    out: Dict[str, object] = {"exp": exp, "kid": kid, "sig": _mac(_secrets()[kid], object_id, exp, kid, sitzung)}
    if sitzung is not None:
        out["s"] = sitzung
    return out


def link_query(signed: Dict[str, object]) -> str:
    """Query string for a result of sign()."""
    q = f"exp={signed['exp']}&kid={signed['kid']}&sig={signed['sig']}"
    if signed.get("s"):
        q += f"&s={signed['s']}"
    return q


def verify(object_id: int, exp: Optional[int], kid: Optional[str], sig: Optional[str],
           now: Optional[float] = None, sitzung: Optional[str] = None) -> bool:
    """True only for an unexpired signature from a known kid for this id
    (and this session handle, when the link carries one). Whether the session
    is still open is the caller's check (link_sitzung.beendet)."""
    if exp is None or not kid or not sig:
        return False
    if sitzung is not None and not valid_sitzung(sitzung):
        return False
    secret = _secrets().get(kid)
    if secret is None:
        return False
    t = int(now if now is not None else time.time())
    if int(exp) < t:
        return False
    # Reject links that claim a lifetime longer than we ever issue — a leaked
    # secret must not mint week-long URLs that this check would honour.
    if int(exp) > t + MAX_TTL_SECONDS + _SKEW_SECONDS:
        return False
    return hmac.compare_digest(_mac(secret, object_id, int(exp), kid, sitzung), str(sig))
