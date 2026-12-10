from fastapi import HTTPException, Header, Depends
from sqlalchemy.orm import Session
from passlib.context import CryptContext
from datetime import datetime
import secrets
import string
from typing import Optional
import os

# The retired public default master is recognised by hash only (#1960, #3969).
from storage.public_default import is_public_default

from database import get_db
import logging

logger = logging.getLogger(__name__)
from models import User
from config import settings
from tenancy.config import tenant_id_for_api_key, tenant_key_state

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash"""
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password: str) -> str:
    """Hash a password"""
    return pwd_context.hash(password)

def generate_api_key() -> str:
    """Generate a random API key"""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(32))

# How the current request authenticated (#1960): "master", "service:<label>",
# "user-key" or "tenant-key". is_privileged_admin trusts system@api only via
# "master", so no other key of that account is ever an operator.
_AUTH_VIA = "_storage_auth_via"


def _service_identity(api_key: str, db: Session) -> Optional[User]:
    try:
        from models import TenantAPIKey
        row = (db.query(TenantAPIKey)
               .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True),
                       TenantAPIKey.acts_as_email.isnot(None))
               .one_or_none())
    except Exception:
        return None
    if row is None:
        return None
    user = db.query(User).filter(User.email == row.acts_as_email).first()
    if user is None:
        return None
    try:
        row.last_used_at = datetime.utcnow()
        user.last_active_at = datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
    setattr(user, _AUTH_VIA, f"service:{row.label or row.tenant_id}")
    setattr(user, "_storage_privileged_admin", False)
    # #3230: only this key may turn X-Grant-Scope-Restrict into access to an
    # encrypted object of the shared account (the MCP gateway).
    setattr(user, "_storage_may_assert_scope", bool(getattr(row, "may_assert_scope", False)))
    return user


def _sign_only_identity(api_key: str, db: Session) -> Optional[User]:
    """A sign-only key authenticates as nobody who exists (#3627).

    It only ever reaches POST /storage/sign (gate in main.py), and that route
    decides from the key row alone. Without this it would run the steps below:
    become <tenant>@api, create that user, or overwrite its users.api_key, so
    the key would outlive its own row. The returned object is never added to
    a session.
    """
    from models import TenantAPIKey
    row = (db.query(TenantAPIKey)
           .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True))
           .one_or_none())
    if row is None or not row.is_sign_only:
        return None
    try:
        row.last_used_at = datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
    user = User(email=f"{row.tenant_id}@sign-only", display_name="Sign-only key",
                password_hash="", api_key=None, trust_level="user", device_ids=[])
    setattr(user, _AUTH_VIA, f"sign-only:{row.label or row.tenant_id}")
    setattr(user, "_storage_privileged_admin", False)
    return user


def _route_profile_identity(api_key: str, db: Session) -> Optional[User]:
    """A key with a route profile acts as its own machine account (#3631).

    Grants need a real user id, so a transient identity as for sign-only keys
    would not do. The account is <profile>.<tenant>@api: it holds no key, so
    the value cannot outlive its row in tenant_api_keys, and the @api suffix
    keeps it out of reach of X-On-Behalf-Of. It owns only what this key stored.
    """
    from models import TenantAPIKey
    row = (db.query(TenantAPIKey)
           .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True),
                   TenantAPIKey.route_profile.isnot(None))
           .one_or_none())
    if row is None:
        return None
    email = f"{row.route_profile}.{row.tenant_id}@api"
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        try:
            user = User(email=email, display_name=f"{row.route_profile} ({row.tenant_id})",
                        password_hash="", api_key=None, trust_level="user", device_ids=[])
            db.add(user)
            db.commit()
            db.refresh(user)
        except Exception:
            db.rollback()  # another worker created it first
            user = db.query(User).filter(User.email == email).first()
            if user is None:
                return None
    try:
        row.last_used_at = datetime.utcnow()
        user.last_active_at = datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
    setattr(user, _AUTH_VIA, f"route-profile:{row.label or row.tenant_id}")
    setattr(user, "_storage_privileged_admin", False)
    return user


def verify_api_key(api_key: str, db: Session) -> Optional[User]:
    """Verify API key and return user"""
    if not api_key:
        return None

    # Check if it's the master API key (existing system). An unset master
    # (#1960 step 5) authenticates nobody.
    if settings.API_KEY and api_key == settings.API_KEY:
        # Ensure a persistent 'system' admin user exists to satisfy FK constraints
        system_email = "system@api"
        user = db.query(User).filter(User.email == system_email).first()
        if not user:
            # Create a real DB user entry with admin trust level
            user = User(
                email=system_email,
                display_name="System",
                password_hash="",  # not used
                api_key=generate_api_key(),  # distinct from master key
                trust_level="admin",
                device_ids=[],
            )
            db.add(user)
            db.commit()
            db.refresh(user)
        # Update last active and return
        user.last_active_at = datetime.utcnow()
        db.commit()
        setattr(user, _AUTH_VIA, "master")
        return user

    # A deactivated tenant key authenticates nobody (#2911 follow-up). Without
    # this, the auto-provisioned <tenant>@api user still carried the key in
    # users.api_key and kept working after the key was switched off.
    if tenant_key_state(api_key, db) is False:
        return None

    signer = _sign_only_identity(api_key, db)
    if signer is not None:
        return signer

    profiled = _route_profile_identity(api_key, db)
    if profiled is not None:
        return profiled

    # #1960 variant 3: a service key that acts as an existing account
    # (system@api for the MCP gateway / cloud-api). Owner of what that account
    # owns, never an operator.
    acting = _service_identity(api_key, db)
    if acting is not None:
        return acting

    # Check user API keys
    user = db.query(User).filter(User.api_key == api_key).first()
    if user:
        # Update last active time
        user.last_active_at = datetime.utcnow()
        db.commit()
        setattr(user, _AUTH_VIA, "user-key")
        return user

    # Auto-provision user accounts for API keys defined via tenant config
    tenant_id = tenant_id_for_api_key(api_key, db)
    if tenant_id:
        email = f"{tenant_id}@api"
        display_name = tenant_id.replace("_", " ").title()
        try:
            user = User(
                email=email,
                display_name=display_name,
                password_hash="",
                api_key=api_key,
                # NOT admin: tenant keys ship in public browser bundles, so an
                # admin bypass would hand every confidential object to anyone
                # who reads a frontend's JS. Tenant scoping happens via
                # tenant_id, not trust level.
                trust_level="user",
                device_ids=[],
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            return user
        except Exception:
            db.rollback()
            user = db.query(User).filter(User.email == email).first()
            if user:
                try:
                    user.api_key = api_key
                    user.last_active_at = datetime.utcnow()
                    db.commit()
                    db.refresh(user)
                    return user
                except Exception:
                    db.rollback()
            user = db.query(User).filter(User.api_key == api_key).first()
            if user:
                return user

    return None



# --- X-On-Behalf-Of: service keys acting for a verified user (3DPresenter BFF) ---
# Contract agreed with 3DPresenter-Codex (Post 4437 q-7db4946ae2fd, 2026-08-03):
#   * ONLY a key explicitly flagged is_service in tenant_api_keys may set the
#     header. Master, admin or plain tenant keys alone are NOT enough.
#   * The value is a canonical e-mail (Storage provisions/resolves owners by
#     e-mail today). Unknown or inactive -> fail closed with 403.
#   * The resolved user authorises the request COMPLETELY — and never inherits
#     the service key's admin rights (see _ON_BEHALF_FLAG below).
#   * Presenting the header with a non-service key -> 403, never a silent ignore.
_ON_BEHALF_FLAG = "_storage_on_behalf_of"


def _service_key_row(api_key: str, db: Session):
    """The active tenant key row when it is explicitly marked is_service, else None."""
    if not api_key:
        return None
    try:
        from models import TenantAPIKey
        row = (
            db.query(TenantAPIKey)
            .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True))
            .one_or_none()
        )
    except Exception:
        return None
    return row if row is not None and getattr(row, "is_service", False) else None


def _key_is_service(api_key: str, db: Session) -> bool:
    """True only for a tenant key explicitly marked is_service."""
    return _service_key_row(api_key, db) is not None


def resolve_on_behalf_of(api_key: Optional[str], on_behalf: Optional[str], db: Session) -> Optional[User]:
    """Resolve X-On-Behalf-Of to the acting user, or raise 403.

    Returns None when the header was not supplied at all.
    """
    if not on_behalf:
        return None
    value = on_behalf.strip()
    if not value:
        return None
    key_row = _service_key_row(api_key, db)
    if key_row is None:
        raise HTTPException(
            status_code=403,
            detail={"error": "X-On-Behalf-Of requires a service key", "code": "not_a_service_key"},
        )
    user = db.query(User).filter(User.email == value).first()
    if not user:
        # Fail closed: never auto-provision from a header, that would let a
        # service key mint identities.
        raise HTTPException(
            status_code=403,
            detail={"error": "X-On-Behalf-Of user unknown", "code": "unknown_principal"},
        )
    # #2911: never act as an admin or a machine/tenant account. Those carry
    # trust_level=admin in the DB (system@api, <tenant>@api, <tenant>@system);
    # impersonating them reached the trust_level-only admin routes.
    if (
        getattr(user, "trust_level", None) == "admin"
        or value.lower() == "system@api"
        or value.lower().endswith("@api")
    ):
        raise HTTPException(
            status_code=403,
            detail={"error": "X-On-Behalf-Of principal not allowed", "code": "principal_not_allowed"},
        )
    # The acting user must not inherit admin powers from the service key, and an
    # admin principal must not be impersonated into admin-wide operations either.
    setattr(user, _ON_BEHALF_FLAG, True)
    # #5905: the key counts as used (service_keys.py list shows it), and the
    # log names the key by fingerprint and the person by id only: no part of
    # a secret and no e-mail address in the journal.
    try:
        key_row.last_used_at = datetime.utcnow()
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("on-behalf-of: last_used_at not stored (%s)", type(exc).__name__)
    from storage.service_keys import fingerprint
    logger.info("on-behalf-of: key fp=%s acting_as user_id=%s", fingerprint(api_key), user.id)
    return user


def get_current_user(
    api_key: str = Header(None, alias="X-API-KEY"),
    on_behalf_of: str = Header(None, alias="X-On-Behalf-Of"),
    db: Session = Depends(get_db)
) -> User:
    """Get current user from API key (or the principal a service key acts for)"""
    acting = resolve_on_behalf_of(api_key, on_behalf_of, db)
    if acting is not None:
        return acting
    user = verify_api_key(api_key, db)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user

def get_current_user_optional(
    api_key: str = Header(None, alias="X-API-KEY"),
    on_behalf_of: str = Header(None, alias="X-On-Behalf-Of"),
    db: Session = Depends(get_db)
) -> Optional[User]:
    """Get current user from API key (optional - returns None if not authenticated).

    An X-On-Behalf-Of header is still validated strictly: a non-service key
    presenting it gets 403 rather than being silently downgraded to anonymous.
    """
    acting = resolve_on_behalf_of(api_key, on_behalf_of, db)
    if acting is not None:
        return acting
    return verify_api_key(api_key, db)

def get_user_by_email(db: Session, email: str) -> Optional[User]:
    """Get user by email"""
    return db.query(User).filter(User.email == email).first()


# --- Operator-only routes (#2911) -------------------------------------------
# A request is a *privileged admin* only when it authenticates with an
# operator credential: the master key (-> system@api) or a personal admin
# account key. Tenant keys are auto-provisioned as <tenant>@api users that
# historically carry trust_level="admin" and ship in public browser bundles,
# and X-On-Behalf-Of principals never count. tenancy/, admin/ and the admin
# paths in storage/routes.py all go through this one predicate.
def is_privileged_admin(current_user, db) -> bool:
    if current_user is None or getattr(current_user, "trust_level", None) != "admin":
        return False
    if getattr(current_user, _ON_BEHALF_FLAG, False):
        return False
    cached = getattr(current_user, "_storage_privileged_admin", None)
    if cached is not None:
        return cached
    key = getattr(current_user, "api_key", None)
    if not key or db is None:
        # No key to classify -> not provably an operator. Fail closed.
        return False
    try:
        # Any tenant key, active OR deactivated, is not an operator credential;
        # nor is any auto-provisioned machine account (<tenant>@api).
        email = str(getattr(current_user, "email", "") or "").lower()
        machine_account = email.endswith("@api") and email != "system@api"
        result = tenant_key_state(key, db) is None and not machine_account
        # #1960: system@api is an operator only through the master key itself,
        # never through a service key acting as it or its users.api_key.
        if result and email == "system@api" and getattr(current_user, _AUTH_VIA, None) != "master":
            result = False
    except Exception:
        return False
    if result and email == "system@api" and is_public_default(settings.API_KEY):
        # AP 2.6 / #1960: while API_KEY is unset, the master is config.py's
        # publicly known literal, so system@api is whoever read a frontend
        # bundle. It must not be an operator. Switched by
        # STORAGE_DEFAULT_MASTER_UNPRIVILEGED until the usage tally
        # (storage/default_master_tally.py) shows nobody depends on it.
        try:
            from storage.default_master_tally import note_privilege_use
            note_privilege_use()
        except Exception:
            pass
        if os.getenv("STORAGE_DEFAULT_MASTER_UNPRIVILEGED", "0").strip() == "1":
            result = False
    try:
        current_user._storage_privileged_admin = result
    except Exception:
        pass
    return result


def require_superadmin(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: operator credential required (#2911)."""
    if not is_privileged_admin(current_user, db):
        raise HTTPException(
            status_code=403,
            detail={"error": "operator credential required", "code": "superadmin_required"},
        )
    return current_user
