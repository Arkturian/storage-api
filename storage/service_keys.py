"""Service keys with a route profile, created without hand edits (#4359).

A service such as project-api needs a key of *its* instance's storage-api
that is limited to one route profile (storage/route_profiles.py). Until
29.11.2026 such keys were inserted into the database by hand. This module is
the one place that creates, lists and deactivates them, so the customer run
(Kundenlauf) can set them up on a fresh instance.

Rules:
  * The key value is generated here and written only into the target env
    file (mode 0600). Callers see its fingerprint and length, never the value.
  * Only profiles whose rights are fully described by profile, scopes and
    publish kinds are supported (``SUPPORTED``). Keys that need other flags
    (may_*) stay an operator task. is_service is set only where the profile
    itself confines it: storing for a person (ki-ablage, 6701/I21;
    personen-ablage, #7056), the portal (portal-dienst, #4821), binding post
    media for a person (post-signer, #7025).
  * A scope is one exact name, or ``<kind>:*`` for a kind the profile owns
    (storage/scope_rules.py). Every other wildcard is refused.
  * A profile key never becomes ``tenants.default_api_key``; that would make
    it the tenant's general key.
  * Keys are deactivated, never deleted, so their history stays readable.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

from sqlalchemy.orm import Session

from models import Tenant, TenantAPIKey
from storage import route_profiles, scope_rules
from storage.env_file import EnvFile


@dataclass(frozen=True)
class ProfileRule:
    """What a key of this profile needs besides the profile name.

    fixed_scopes / fixed_publish: the profile has exactly these; the command
    sets them when none are given and refuses any other value.
    wildcard_kinds: kinds for which ``<kind>:*`` is accepted as a scope.
    publish_kinds: target kinds a key of this profile may be given (--publish)."""
    scope_required: bool
    scopes_allowed: bool
    wildcard_kinds: frozenset = frozenset()
    publish_kinds: frozenset = frozenset()
    fixed_scopes: tuple = ()
    fixed_publish: tuple = ()
    # 6701/I21: the key may send X-On-Behalf-Of. Only for a profile whose
    # positive list and upload check keep that to storing (ki-ablage).
    is_service: bool = False
    # #4821: the key may name the uploader's home tenant (X-Caller-Tenant, #4009).
    may_assert_origin: bool = False
    # #4821: an active key of the tenant with exactly these flags and no profile
    # (created by hand before the profile existed) is narrowed to the profile.
    adopt_unprofiled: bool = False


SUPPORTED = {
    # 6725/I2: optionally aufgabe:* with --publish aufgabe for task attachments.
    route_profiles.PROJECT_UPLOADER: ProfileRule(scope_required=True, scopes_allowed=True,
                                                 wildcard_kinds=frozenset({"aufgabe"}),
                                                 publish_kinds=frozenset({"aufgabe"})),
    route_profiles.YOUTUBE_UPLOADER: ProfileRule(scope_required=False, scopes_allowed=False),
    route_profiles.INGEST: ProfileRule(scope_required=False, scopes_allowed=False),
    # #5661: the nightly customer walk (Projekt 54/I2), own files only.
    route_profiles.RUNDGANG: ProfileRule(scope_required=False, scopes_allowed=False),
    # 6689/I2: content-api publishes chat attachments and is their only signer.
    # 6701/I21: api-ai stores encrypted results for a person; no scopes to sign.
    route_profiles.KI_ABLAGE: ProfileRule(scope_required=False, scopes_allowed=False, is_service=True),
    # #4821: cloud-api of a customer instance, private media of its people.
    route_profiles.PORTAL_DIENST: ProfileRule(scope_required=False, scopes_allowed=False, is_service=True,
                                              may_assert_origin=True, adopt_unprofiled=True),
    # #5611: the theme writer (MCP gateway) and reader (markdown-api) of an instance.
    route_profiles.PDF_THEMES_SCHREIBER: ProfileRule(scope_required=False, scopes_allowed=False),
    route_profiles.PDF_THEMES_LESER: ProfileRule(scope_required=False, scopes_allowed=False),
    # Projekt 67 / I7: cloud-api's onboarding registers a customer's Drive view as root.
    route_profiles.REFERENZ_WURZELN: ProfileRule(scope_required=False, scopes_allowed=False),
    # #7025: content-api of an instance signs, binds and publishes post media
    # only (content-post:*). is_service: binding and unbinding act for the
    # person (X-On-Behalf-Of on /storage/objects/{id}/grants), confined to the
    # five routes of the profile.
    route_profiles.POST_SIGNER: ProfileRule(scope_required=True, scopes_allowed=True,
                                            wildcard_kinds=frozenset({"content-post"}),
                                            publish_kinds=frozenset({"content-post"}),
                                            fixed_scopes=("content-post:*",), fixed_publish=("content-post",),
                                            is_service=True),
    # #7056/#7057: content-api and drive-api store a person's own file for her.
    route_profiles.PERSONEN_ABLAGE: ProfileRule(scope_required=False, scopes_allowed=False, is_service=True),
    route_profiles.CHAT_SIGNER: ProfileRule(scope_required=True, scopes_allowed=True,
                                            wildcard_kinds=frozenset({"chat"}),
                                            publish_kinds=frozenset({"chat"}),
                                            fixed_scopes=("chat:*",), fixed_publish=("chat",)),
}

_KEY_BYTES = 32


class ServiceKeyError(Exception):
    """A refused request. ``code`` is stable for callers and tests."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def fingerprint(value: str) -> str:
    """First 12 hex of sha256, the fingerprint used in issues and posts."""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class KeyInfo:
    rowid: Optional[int]
    tenant_id: str
    route_profile: str
    scopes: tuple
    publish: tuple
    label: Optional[str]
    is_active: bool
    fingerprint: str
    length: int
    last_used_at: Optional[datetime]


@dataclass(frozen=True)
class Outcome:
    """Result of create: ``created``, ``unchanged``, ``rotated`` or ``narrowed`` (#4821)."""
    action: str
    key: KeyInfo
    deactivated: Optional[KeyInfo] = None
    backup: Optional[Path] = None


def _scopes_of(row: TenantAPIKey) -> tuple:
    return tuple(s for s in (row.sign_scopes or "").split(",") if s)


def _publish_of(row: TenantAPIKey) -> tuple:
    return tuple(s for s in (row.publish_families or "").split(",") if s)


class ServiceKeyService:
    """Creates, lists and deactivates route-profile keys in one database."""

    def __init__(self, db: Session, token_factory=None):
        self._db = db
        self._token = token_factory or (lambda: secrets.token_urlsafe(_KEY_BYTES))

    # -- reading -----------------------------------------------------------
    def _info(self, row: TenantAPIKey) -> KeyInfo:
        rowid = self._rowid(row)
        return KeyInfo(rowid=rowid, tenant_id=row.tenant_id, route_profile=row.route_profile,
                       scopes=_scopes_of(row), publish=_publish_of(row), label=row.label, is_active=bool(row.is_active),
                       fingerprint=fingerprint(row.api_key), length=len(row.api_key),
                       last_used_at=row.last_used_at)

    def _rowid(self, row: TenantAPIKey) -> Optional[int]:
        if self._db.bind is None or self._db.bind.dialect.name != "sqlite":
            return None
        from sqlalchemy import text
        res = self._db.execute(text("SELECT rowid FROM tenant_api_keys WHERE api_key = :k"),
                               {"k": row.api_key}).first()
        return res[0] if res else None

    def list(self, tenant_id: Optional[str] = None) -> List[KeyInfo]:
        q = self._db.query(TenantAPIKey).filter(TenantAPIKey.route_profile.isnot(None))
        if tenant_id:
            q = q.filter(TenantAPIKey.tenant_id == tenant_id)
        return [self._info(r) for r in q.order_by(TenantAPIKey.created_at).all()]

    # -- validation --------------------------------------------------------
    def _check(self, profile: str, tenant_id: str, scopes: Sequence[str],
               publish: Sequence[str] = ()) -> tuple:
        """Validate a request; returns (scopes, publish) as they will be stored."""
        rule = SUPPORTED.get(profile)
        if rule is None:
            raise ServiceKeyError("profile_not_supported",
                                  f"profile {profile!r} is not created by this command "
                                  f"(supported: {', '.join(sorted(SUPPORTED))})")
        if rule.fixed_scopes:
            if scopes and sorted(scopes) != sorted(rule.fixed_scopes):
                raise ServiceKeyError("scope_not_allowed",
                                      f"profile {profile} has exactly the scope(s) {', '.join(rule.fixed_scopes)}")
            scopes = rule.fixed_scopes
        if rule.fixed_publish:
            if publish and sorted(publish) != sorted(rule.fixed_publish):
                raise ServiceKeyError("publish_not_allowed",
                                      f"profile {profile} publishes exactly to {', '.join(rule.fixed_publish)}")
            publish = rule.fixed_publish
        if rule.scope_required and not scopes:
            raise ServiceKeyError("scope_required", f"profile {profile} needs at least one --scope")
        if scopes and not rule.scopes_allowed:
            raise ServiceKeyError("scope_not_allowed", f"profile {profile} takes no --scope")
        for s in scopes:
            if not s or "," in s or s != s.strip():
                raise ServiceKeyError("invalid_scope", "a scope is one exact name without commas")
            if "*" in s and scope_rules.wildcard_kind(s) not in rule.wildcard_kinds:
                raise ServiceKeyError("invalid_scope",
                                      "a scope is one exact name; a wildcard only as <kind>:* for a kind of this profile")
            if "*" not in s and scope_rules.is_reserved(s) and scope_rules.reserved_owner(s) != profile:
                raise ServiceKeyError("scope_reserved", f"scopes of kind {scope_rules.scope_kind(s)!r} belong to another profile")
        for kind in publish:
            if kind not in rule.publish_kinds:
                raise ServiceKeyError("publish_not_allowed", f"profile {profile} may not publish to {kind!r}")
            if f"{kind}:*" not in scopes:
                raise ServiceKeyError("publish_without_scope", f"--publish {kind} needs --scope {kind}:*")
        if self._db.query(Tenant).filter(Tenant.id == tenant_id).one_or_none() is None:
            raise ServiceKeyError("tenant_unknown", f"tenant {tenant_id!r} does not exist on this instance")
        return tuple(scopes), tuple(publish)

    def _active_row(self, value: str) -> Optional[TenantAPIKey]:
        return (self._db.query(TenantAPIKey)
                .filter(TenantAPIKey.api_key == value, TenantAPIKey.is_active.is_(True)).one_or_none())

    @staticmethod
    def _matches(row: TenantAPIKey, profile: str, tenant_id: str, scopes: Sequence[str],
                 publish: Sequence[str] = ()) -> bool:
        return (row.route_profile == profile and row.tenant_id == tenant_id
                and sorted(_scopes_of(row)) == sorted(scopes)
                and sorted(_publish_of(row)) == sorted(publish))

    @staticmethod
    def _adoptable(row: TenantAPIKey, profile: str, tenant_id: str) -> bool:
        """#4821: a hand-made key that has exactly what the profile grants and nothing more."""
        rule = SUPPORTED[profile]
        if not rule.adopt_unprofiled or row.route_profile is not None or row.tenant_id != tenant_id:
            return False
        if bool(row.is_service) != rule.is_service or bool(row.may_assert_origin) != rule.may_assert_origin:
            return False
        extra = (row.may_assert_scope, getattr(row, "may_assert_mensch", False), row.may_set_owner,
                 row.may_attach_hls, row.may_create_share_links, row.sign_only, row.sign_tenants,
                 row.sign_scopes, row.publish_families, row.acts_as_email,
                 getattr(row, "may_sign_encrypted", False), getattr(row, "may_sign_intern", False))
        return not any(extra)

    # -- writing -----------------------------------------------------------
    def create(self, *, profile: str, tenant_id: str, scopes: Iterable[str], label: str,
               env_file: EnvFile, var: str, rotate: bool = False, publish: Iterable[str] = ()) -> Outcome:
        """Make sure ``var`` in ``env_file`` holds an active key of this profile.

        unchanged: the file already holds an active key with exactly this
        profile, tenant and scopes. rotated (only with ``rotate``): a new key
        replaces the one in the file, the old one is deactivated. Anything
        else already in the variable is refused.
        """
        scopes, publish = self._check(profile, tenant_id, tuple(scopes), tuple(publish))
        if not label or not label.strip():
            raise ServiceKeyError("label_required", "--label names the service that uses the key")

        current = env_file.get(var)
        old_row = self._active_row(current) if current else None
        if current is not None:
            if old_row is not None and self._matches(old_row, profile, tenant_id, scopes, publish) and not rotate:
                return Outcome("unchanged", self._info(old_row))
            if old_row is not None and not rotate and self._adoptable(old_row, profile, tenant_id):
                old_row.route_profile = profile
                self._db.commit()
                return Outcome("narrowed", self._info(old_row))
            if not rotate:
                raise ServiceKeyError("var_in_use",
                                      f"{var} already holds a value that is not an active key with this "
                                      "profile, tenant and scope; use --rotate to replace it")
            if old_row is not None and old_row.route_profile is None:
                raise ServiceKeyError("not_a_profile_key",
                                      f"{var} holds a key without route profile; this command does not replace it")

        value = self._token()
        row = TenantAPIKey(api_key=value, tenant_id=tenant_id, label=label.strip(), is_active=True,
                           route_profile=profile, is_service=SUPPORTED[profile].is_service,
                           may_assert_origin=SUPPORTED[profile].may_assert_origin,
                           sign_tenants=tenant_id if scopes else None,
                           sign_scopes=",".join(scopes) if scopes else None,
                           publish_families=",".join(publish) if publish else None)
        self._db.add(row)
        deactivated = None
        if rotate and old_row is not None:
            old_row.is_active = False
        try:
            self._db.flush()
            backup = env_file.set(var, value)
        except Exception:
            self._db.rollback()
            raise
        try:
            self._db.commit()
        except Exception:
            self._db.rollback()
            env_file.restore(backup)
            raise
        if rotate and old_row is not None:
            deactivated = self._info(old_row)
        return Outcome("rotated" if rotate and current is not None else "created", self._info(row),
                       deactivated=deactivated, backup=backup)

    def revoke(self, fp: str) -> KeyInfo:
        """Deactivate the one active profile key with this fingerprint."""
        fp = (fp or "").strip().lower()
        if len(fp) != 12 or any(c not in "0123456789abcdef" for c in fp):
            raise ServiceKeyError("invalid_fingerprint", "--fp takes the 12 hex characters of the fingerprint")
        hits = [r for r in self._db.query(TenantAPIKey).filter(TenantAPIKey.is_active.is_(True)).all()
                if fingerprint(r.api_key) == fp]
        if not hits:
            raise ServiceKeyError("not_found", "no active key with this fingerprint")
        if len(hits) > 1:
            raise ServiceKeyError("ambiguous", "more than one active key has this fingerprint")
        row = hits[0]
        if row.route_profile is None:
            raise ServiceKeyError("not_a_profile_key", "this command only deactivates keys with a route profile")
        row.is_active = False
        self._db.commit()
        return self._info(row)
