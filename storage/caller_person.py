"""#4969: the person behind the MCP gateway, for binding their uploads.

A human who works through the gateway (login or OAuth connector such as
ChatGPT) has no storage scope of their own: the gateway binds uploads only to
a verified agent (`cloud-session:<Name>`). Such an upload was bound to nobody,
so neither the person nor the agent they meant could reach it.

The gateway now sends the e-mail of the verified JWT as X-Caller-Person, for
humans only. storage-api believes it only from an active key flagged
may_assert_scope (the gateway) or from the instance's own master key, and
then binds new uploads to `cloud-user:<storage user id>` of an EXISTING
principal. It never creates one, admin and machine principals never count,
and reading is not widened by this header (#4969 stage 1, Alex 03.12.).

A missing, untrusted or unknown header binds nothing; that is not an error.
"""
import contextvars
from typing import Optional

from storage.origin_tenant import _is_master

HEADER = b"x-caller-person"
_raw: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("caller_person_raw", default=None)
_api_key: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("caller_person_key", default=None)


def _key_may_assert(key: str, db) -> bool:
    if _is_master(key):
        return True
    try:
        from models import TenantAPIKey
        row = (db.query(TenantAPIKey)
               .filter(TenantAPIKey.api_key == key, TenantAPIKey.is_active.is_(True)).one_or_none())
    except Exception as exc:  # a broken lookup must bind nothing, but say so
        print(f"⚠️ caller-person: key lookup failed ({type(exc).__name__}), nothing bound", flush=True)
        return False
    # Only the gateway's flag. may_assert_origin (cloud-api portal keys) marks
    # the origin tenant of uploads, it does not speak for a person here.
    return bool(row is not None and getattr(row, "may_assert_scope", False))


def scope(db) -> Optional[str]:
    """`cloud-user:<id>` of the asserted person, or None."""
    raw, key = _raw.get(), _api_key.get()
    if not raw or not key or db is None:
        return None
    addr = raw.strip().lower()
    if "@" not in addr or len(addr) > 320 or addr.endswith("@api"):
        return None
    if not _key_may_assert(key, db):
        return None
    from models import User
    user = db.query(User).filter(User.email == addr).first()
    if user is None or getattr(user, "trust_level", None) == "admin":
        return None
    return f"cloud-user:{int(user.id)}"


class CallerPersonHeader:
    """ASGI middleware: remember X-Caller-Person and X-API-KEY for this request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope_, receive, send):
        if scope_.get("type") != "http":
            await self.app(scope_, receive, send)
            return
        value = api_key = None
        for k, v in scope_.get("headers") or []:
            kl = k.lower()
            if kl == HEADER:
                value = v.decode("latin-1").strip()[:320] or None
            elif kl == b"x-api-key":
                api_key = v.decode("latin-1").strip() or None
        if value is None:
            await self.app(scope_, receive, send)
            return
        tokens = (_raw.set(value), _api_key.set(api_key))
        try:
            await self.app(scope_, receive, send)
        finally:
            _raw.reset(tokens[0])
            _api_key.reset(tokens[1])
