"""Storage principals: the one way a person's storage user comes into being.

Used by POST /storage/principals/ensure (a backend's first-login call) and by
the admin ownership transfer (#5584). A principal has no local login
(password_hash empty, AuthAPI owns authentication), a key of its own that is
never handed out, and trust_level "user", never admin. Addresses are stored
lower-case. Idempotent: an existing address returns the existing row.
"""
from __future__ import annotations

from typing import Optional, Tuple

from sqlalchemy.orm import Session

from models import User


class UngueltigeAdresse(ValueError):
    """Not a canonical e-mail address."""


def kanonisch(email: Optional[str]) -> str:
    e = (email or "").strip().lower()
    if not e or "@" not in e or len(e) > 320:
        raise UngueltigeAdresse("a canonical e-mail address is required")
    return e


def sicherstellen(db: Session, email: str, display_name: Optional[str] = None,
                  *, commit: bool = True) -> Tuple[User, bool]:
    """(user, created). With commit=False the new row is only flushed, so a
    caller can make it part of its own transaction."""
    from auth import generate_api_key

    e = kanonisch(email)
    existing = db.query(User).filter(User.email == e).first()
    if existing:
        return existing, False
    user = User(
        email=e,
        display_name=(display_name or e.split("@")[0])[:255],
        password_hash="",
        api_key=generate_api_key(),
        trust_level="user",
        device_ids=[],
    )
    db.add(user)
    if not commit:
        db.flush()
        return user, True
    try:
        db.commit()
        db.refresh(user)
    except Exception:
        # Concurrent first login for the same address: take the row the other
        # request created instead of failing.
        db.rollback()
        user = db.query(User).filter(User.email == e).first()
        if not user:
            raise
        return user, False
    return user, True


def finden(db: Session, email: str) -> Optional[User]:
    """#7538: the principal of a person, only looked up, never created. None
    for an unknown address and for machine accounts (`…@api`)."""
    e = kanonisch(email)
    if ist_maschinenkonto(e):
        return None
    return db.query(User).filter(User.email == e).first()


def ist_maschinenkonto(email: Optional[str]) -> bool:
    """Accounts storage-api makes for keys, never people: system@api for the
    master key and <tenant>@api / <profile>.<tenant>@api for tenant and profile
    keys (auth.py). The auth-api does not know them; they are never private."""
    return (email or "").strip().lower().endswith("@api")
