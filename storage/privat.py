"""Uploads of private accounts are always stored encrypted (Projekt 39, N1).

storage-api sees no JWT. Who owns an upload it only learns from checked
sources: the person of ``X-On-Behalf-Of`` (service keys only, ``auth.py``)
and the agent or person scopes a key binds at upload (``grant_scope``:
``cloud-session:<Agent>``, ``cloud-session-x:<hex name>``,
``cloud-user:<storage user id>``). Whether one of them is private only the
auth-api knows (I3, ``GET /api/v1/auth/users/privat``).

Rules:
  * One private owner makes the whole upload private.
  * An answer that is missing, an error, a 404 (unknown or inactive) or an
    owner that cannot be resolved is "unknown": the upload is refused with
    503 ``privat_status_unbekannt``. Nothing is stored, never plaintext.
  * Only "private" is cached, for ``ttl`` seconds per owner. "Not private" is
    asked again before every upload (#4868): a cached "not private" would let
    a process store plaintext for up to ``ttl`` seconds after the account
    became private. A stale "private" only encrypts once too often, which is
    safe. "Unknown" is never cached.
  * Whether to ask at all is a switch of the instance (``Schalter``). Off
    means: behave as before this package.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

Inhaber = Tuple[str, str]  # ("agent", name) or ("email", address)
Abfrage = Callable[[str, str], Awaitable[bool]]
Uhr = Callable[[], float]

_SESSION = "cloud-session:"
_SESSION_X = "cloud-session-x:"
_USER = "cloud-user:"


class PrivatStatusUnbekannt(Exception):
    """The private status of an owner could not be established."""

    def __init__(self, grund: str):
        super().__init__(grund)
        self.grund = grund


def inhaber_aus_scopes(scopes: Iterable[str], email_fuer_user_id: Callable[[int], Optional[str]]) -> List[Inhaber]:
    """Owners named by the scopes bound at upload. Other kinds (comm-message:,
    chat:, project scopes) name no account and are skipped. A person or agent
    scope that cannot be resolved raises PrivatStatusUnbekannt."""
    out: List[Inhaber] = []
    for scope in scopes:
        s = scope.strip()
        if s.startswith(_SESSION):
            out.append(("agent", s[len(_SESSION):]))
        elif s.startswith(_SESSION_X):
            raw = s[len(_SESSION_X):]
            try:
                out.append(("agent", bytes.fromhex(raw).decode("utf-8")))
            except (ValueError, UnicodeDecodeError):
                raise PrivatStatusUnbekannt("agent scope not resolvable")
        elif s.startswith(_USER):
            raw = s[len(_USER):]
            email = email_fuer_user_id(int(raw)) if raw.isdigit() else None
            if not email:
                raise PrivatStatusUnbekannt("person scope not resolvable")
            out.append(("email", email))
    return out


@dataclass
class _Eintrag:
    privat: bool
    bis: float


class PrivatKonten:
    """Answers "is this upload private?" in front of the auth-api; only "private" is cached (#4868)."""

    def __init__(self, abfrage: Abfrage, *, ttl: float = 60.0, uhr: Uhr = time.monotonic):
        self._abfrage = abfrage
        self._ttl = ttl
        self._uhr = uhr
        self._cache: Dict[Inhaber, _Eintrag] = {}

    async def ist_privat(self, art: str, wert: str) -> bool:
        key = (art, wert.strip().lower() if art == "email" else wert.strip())
        now = self._uhr()
        hit = self._cache.get(key)
        if hit is not None and hit.privat and hit.bis > now:
            return True
        privat = bool(await self._abfrage(*key))  # raises PrivatStatusUnbekannt
        if privat:
            self._cache[key] = _Eintrag(privat=True, bis=now + self._ttl)
        else:
            # #4868: never remember "not private" -- the next upload asks again.
            self._cache.pop(key, None)
        return privat

    async def upload_privat(self, inhaber: Iterable[Inhaber]) -> bool:
        result = False
        for art, wert in dict.fromkeys(inhaber):
            if await self.ist_privat(art, wert):
                result = True
        return result


def auth_api_abfrage(base_url: str, token_quelle: Callable[[], Awaitable[str]], *, timeout: float = 5.0) -> Abfrage:
    """The real question to the auth-api (I3). 200 -> its ``privat``; 404 and
    every other answer -> PrivatStatusUnbekannt."""
    import httpx

    async def abfrage(art: str, wert: str) -> bool:
        try:
            token = await token_quelle()
        except Exception as exc:  # no identity or no token: unknown, reported upward
            raise PrivatStatusUnbekannt(f"token {type(exc).__name__}")
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.get(f"{base_url}/api/v1/auth/users/privat", params={art: wert},
                                headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise PrivatStatusUnbekannt(f"auth-api {type(exc).__name__}")
        if r.status_code != 200:
            raise PrivatStatusUnbekannt(f"auth-api http {r.status_code}")
        try:
            return bool(r.json()["privat"])
        except (ValueError, KeyError, TypeError):
            raise PrivatStatusUnbekannt("auth-api bad answer")

    return abfrage


class PrivatTor:
    """One question per upload: must it be stored encrypted?

    ``schalter()`` says whether the instance checks at all (Config-API,
    ``funktion.private_konten``). Off: False without asking. On: True when
    an owner is private; raises PrivatStatusUnbekannt when that cannot be
    established."""

    def __init__(self, konten: PrivatKonten, schalter: Callable[[], bool]):
        self._konten = konten
        self._schalter = schalter

    async def verschluesseln_pflicht(self, inhaber_von: Callable[[], Iterable[Inhaber]]) -> bool:
        """``inhaber_von`` is called only when the switch is on: with the
        switch off no owner is resolved, so nothing differs from before N1."""
        if not self._schalter():
            return False
        inhaber = list(inhaber_von())
        if not inhaber:
            return False
        return await self._konten.upload_privat(inhaber)


_tor: Optional[PrivatTor] = None


def tor() -> PrivatTor:
    """The process-wide gate, wired from the environment on first use."""
    global _tor
    if _tor is None:
        from storage.config_fakten import Schnappschuss, private_konten_pruefen
        from storage.service_identity import ServiceIdentityUnavailable, shared

        ident = shared()

        async def token() -> str:
            return await ident.token()

        try:
            base = ident.auth_api_base
        except ServiceIdentityUnavailable:
            base = ""

        async def ohne_identitaet(art: str, wert: str) -> bool:
            raise PrivatStatusUnbekannt("no service identity")

        abfrage = auth_api_abfrage(base, token) if base else ohne_identitaet
        snap = Schnappschuss.from_env()
        _tor = PrivatTor(PrivatKonten(abfrage), lambda: private_konten_pruefen(snap))
    return _tor
