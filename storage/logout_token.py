"""Back-Channel Logout receiver (OpenID Connect Back-Channel Logout 1.0), Projekt 52.

When a browser session ends at the auth-api, it POSTs a signed `logout_token`
to every registered receiver. storage-api ends the link session derived from
the token's `sid` (storage/link_sitzung.py), so every signed link bound to that
login stops opening at once, also when the portal forgot to call
POST /storage/sign/sitzung-ende.

Contract (AuthAPI 42a69ec9, 08.12.2026):
- iss  = the issuer of the instance's OIDC discovery (STORAGE_LOGOUT_ISSUER);
  the discovery document must name the same issuer.
- aud  = this receiver's client id (STORAGE_LOGOUT_CLIENT_ID, default
  `storage-api`, the same on every instance).
- Header alg RS256 with kid; key from the discovery's jwks_uri.
- Claims iss, aud, iat, exp (required), jti, sid, events with the
  back-channel event as an object; never a nonce.

The link handle is `sha256_hex("agentos-dateilink:" + sid)`, the same rule as
cloud-api (#5568) and content-api (#5576). The raw sid never enters a link.

Replays are harmless: ending a session is idempotent, so no jti is stored.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

EVENT = "http://schemas.openid.net/event/backchannel-logout"
KENNUNG_PRAEFIX = "agentos-dateilink:"
MAX_TOKEN_BYTES = 8192
SKEW_S = 60
JWKS_HALTEN_S = 600
JWKS_NEU_FRUEHESTENS_S = 60
DEFAULT_CLIENT_ID = "storage-api"

GetJson = Callable[[str], Dict[str, Any]]


class LogoutTokenUngueltig(Exception):
    """The token is not a valid logout token for this receiver (answer 400)."""


class AusstellerNichtErreichbar(Exception):
    """Discovery or JWKS could not be read (answer 503, the sender retries)."""


def sitzung_aus_sid(sid: str) -> str:
    """The link handle of a login: 64 lowercase hex characters."""
    return hashlib.sha256((KENNUNG_PRAEFIX + sid).encode("utf-8")).hexdigest()


def _b64url(teil: str) -> bytes:
    return base64.urlsafe_b64decode(teil + "=" * (-len(teil) % 4))


def _uint(teil: str) -> int:
    return int.from_bytes(_b64url(teil), "big")


def _httpx_get_json(url: str) -> Dict[str, Any]:
    import httpx
    with httpx.Client(timeout=5, follow_redirects=False) as c:
        r = c.get(url)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


class JwksQuelle:
    """Public keys of the issuer, read through its OIDC discovery and cached.

    An unknown kid triggers a fresh read at most once per
    JWKS_NEU_FRUEHESTENS_S, so forged kids cannot make storage hammer the
    auth-api."""

    def __init__(self, issuer: str, *, get_json: GetJson = _httpx_get_json,
                 uhr: Callable[[], float] = time.time):
        self._issuer = issuer
        self._get = get_json
        self._uhr = uhr
        self._keys: Dict[str, rsa.RSAPublicKey] = {}
        self._geholt = None  # time of the last successful or attempted read
        self._lock = threading.Lock()

    def _laden(self) -> None:
        try:
            disc = self._get(f"{self._issuer}/.well-known/openid-configuration")
            if disc.get("issuer") != self._issuer:
                raise AusstellerNichtErreichbar("discovery names another issuer")
            uri = disc.get("jwks_uri")
            if not isinstance(uri, str) or not uri.startswith("https://"):
                raise AusstellerNichtErreichbar("discovery without https jwks_uri")
            jwks = self._get(uri)
        except AusstellerNichtErreichbar:
            raise
        except Exception as exc:  # reported upward with the kind only
            raise AusstellerNichtErreichbar(f"jwks {type(exc).__name__}") from None
        keys: Dict[str, rsa.RSAPublicKey] = {}
        for k in jwks.get("keys") or []:
            if not isinstance(k, dict) or k.get("kty") != "RSA" or not isinstance(k.get("kid"), str):
                continue
            if k.get("use", "sig") != "sig" or k.get("alg", "RS256") != "RS256":
                continue
            try:
                keys[k["kid"]] = rsa.RSAPublicNumbers(_uint(k["e"]), _uint(k["n"])).public_key()
            except (KeyError, TypeError, ValueError):
                continue
        self._keys = keys

    def schluessel(self, kid: str) -> rsa.RSAPublicKey:
        with self._lock:
            jetzt = self._uhr()
            veraltet = self._geholt is None or jetzt - self._geholt >= JWKS_HALTEN_S
            unbekannt = kid not in self._keys
            darf_neu = self._geholt is None or jetzt - self._geholt >= JWKS_NEU_FRUEHESTENS_S
            if veraltet or (unbekannt and darf_neu):
                self._geholt = jetzt
                self._laden()
            key = self._keys.get(kid)
        if key is None:
            raise LogoutTokenUngueltig("unknown kid")
        return key


class LogoutPruefer:
    def __init__(self, issuer: str, client_id: str, quelle: JwksQuelle, *,
                 uhr: Callable[[], float] = time.time):
        self.issuer = issuer
        self.client_id = client_id
        self._quelle = quelle
        self._uhr = uhr

    def sid(self, token: Optional[str]) -> str:
        """The sid of a valid logout token; LogoutTokenUngueltig otherwise."""
        if not isinstance(token, str) or not token:
            raise LogoutTokenUngueltig("logout_token missing")
        if len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
            raise LogoutTokenUngueltig("logout_token too long")
        teile = token.split(".")
        if len(teile) != 3:
            raise LogoutTokenUngueltig("not a signed JWT")
        try:
            kopf = json.loads(_b64url(teile[0]))
            claims = json.loads(_b64url(teile[1]))
            sig = _b64url(teile[2])
        except (ValueError, UnicodeDecodeError):
            raise LogoutTokenUngueltig("malformed JWT") from None
        if not isinstance(kopf, dict) or not isinstance(claims, dict):
            raise LogoutTokenUngueltig("malformed JWT")
        if kopf.get("alg") != "RS256":
            raise LogoutTokenUngueltig("alg must be RS256")
        kid = kopf.get("kid")
        if not isinstance(kid, str) or not kid:
            raise LogoutTokenUngueltig("kid missing")
        if kopf.get("typ") not in (None, "logout+jwt", "JWT"):
            raise LogoutTokenUngueltig("wrong typ")
        key = self._quelle.schluessel(kid)
        try:
            key.verify(sig, f"{teile[0]}.{teile[1]}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, UnicodeEncodeError):
            raise LogoutTokenUngueltig("bad signature") from None
        return self._claims(claims)

    def _claims(self, c: Dict[str, Any]) -> str:
        jetzt = self._uhr()
        if c.get("iss") != self.issuer:
            raise LogoutTokenUngueltig("wrong iss")
        aud = c.get("aud")
        if not (aud == self.client_id or (isinstance(aud, list) and self.client_id in aud)):
            raise LogoutTokenUngueltig("wrong aud")
        iat = c.get("iat")
        if isinstance(iat, bool) or not isinstance(iat, (int, float)) or iat > jetzt + SKEW_S:
            raise LogoutTokenUngueltig("bad iat")
        exp = c.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            raise LogoutTokenUngueltig("exp missing")  # required by Back-Channel Logout 1.0
        if exp < jetzt - SKEW_S:
            raise LogoutTokenUngueltig("expired")
        if not isinstance(c.get("jti"), str) or not c["jti"]:
            raise LogoutTokenUngueltig("jti missing")
        events = c.get("events")
        if not isinstance(events, dict) or not isinstance(events.get(EVENT), dict):
            raise LogoutTokenUngueltig("not a back-channel logout event")
        if "nonce" in c:
            raise LogoutTokenUngueltig("nonce not allowed")
        sid = c.get("sid")
        if not isinstance(sid, str) or not sid or len(sid) > 255:
            raise LogoutTokenUngueltig("sid missing")
        return sid


_GET_JSON: GetJson = _httpx_get_json
_shared: Optional[LogoutPruefer] = None
_shared_cfg: Optional[tuple] = None
_shared_lock = threading.Lock()


def pruefer() -> Optional[LogoutPruefer]:
    """The receiver for this instance, or None when no issuer is configured."""
    global _shared, _shared_cfg
    issuer = os.getenv("STORAGE_LOGOUT_ISSUER", "").strip().rstrip("/")
    client_id = os.getenv("STORAGE_LOGOUT_CLIENT_ID", "").strip() or DEFAULT_CLIENT_ID
    if not issuer.startswith("https://"):
        return None
    cfg = (issuer, client_id, _GET_JSON)
    with _shared_lock:
        if _shared is None or _shared_cfg != cfg:
            _shared = LogoutPruefer(issuer, client_id, JwksQuelle(issuer, get_json=_GET_JSON))
            _shared_cfg = cfg
        return _shared
