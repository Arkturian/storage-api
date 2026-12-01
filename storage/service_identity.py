"""storage-api's own identity at the auth-api (service:storage-api).

client_credentials from the environment (EnvironmentFile
/etc/storage-api/ai-client.env, names only here):
STORAGE_API_SERVICE_CLIENT_ID, STORAGE_API_SERVICE_CLIENT_SECRET,
STORAGE_API_SERVICE_TOKEN_URL. The token carries the service's rights
(ai:jev, ai:decisions, users:read-privat); it is minted without audience
and cached until shortly before it expires.

Used by the abuse check (AiApi) and by the private-account question (I3).
"""
from __future__ import annotations

import os
import time
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

Post = Callable[[str, dict], Awaitable[dict]]


class ServiceIdentityUnavailable(Exception):
    """No identity configured, or the auth-api gave no token."""


async def _httpx_post(url: str, data: dict) -> dict:
    import httpx
    async with httpx.AsyncClient(timeout=5) as c:
        r = await c.post(url, data=data)
    r.raise_for_status()
    return r.json()


class ServiceIdentity:
    def __init__(self, client_id: str, client_secret: str, token_url: str, *,
                 post: Post = _httpx_post, uhr: Callable[[], float] = time.time):
        self._cid = client_id
        self._secret = client_secret
        self._url = token_url
        self._post = post
        self._uhr = uhr
        self._token: Optional[str] = None
        self._until = 0.0

    @classmethod
    def from_env(cls, **kw) -> "ServiceIdentity":
        return cls(os.getenv("STORAGE_API_SERVICE_CLIENT_ID", "").strip(),
                   os.getenv("STORAGE_API_SERVICE_CLIENT_SECRET", "").strip(),
                   os.getenv("STORAGE_API_SERVICE_TOKEN_URL", "").strip(), **kw)

    @property
    def configured(self) -> bool:
        return bool(self._cid and self._secret and self._url)

    @property
    def auth_api_base(self) -> str:
        """scheme://host of the token URL: the auth-api this identity belongs to."""
        parts = urlsplit(self._url)
        if not (parts.scheme and parts.netloc):
            raise ServiceIdentityUnavailable("no token url")
        return f"{parts.scheme}://{parts.netloc}"

    async def token(self) -> str:
        if self._token and self._uhr() < self._until:
            return self._token
        if not self.configured:
            raise ServiceIdentityUnavailable("no service identity")
        try:
            j = await self._post(self._url, {"grant_type": "client_credentials",
                                             "client_id": self._cid, "client_secret": self._secret})
            tok = j["access_token"]
            ttl = int(j.get("expires_in", 3600))
        except Exception as exc:  # reported upward with the kind only, never the body
            raise ServiceIdentityUnavailable(f"token {type(exc).__name__}")
        self._token = tok
        self._until = self._uhr() + max(60, ttl - 120)
        return tok


_shared: Optional[ServiceIdentity] = None


def shared() -> ServiceIdentity:
    """The process-wide identity, read from the environment once."""
    global _shared
    if _shared is None:
        _shared = ServiceIdentity.from_env()
    return _shared
