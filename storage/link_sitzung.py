"""Session-bound signed links: ending a session (Projekt 52, 7038/I3).

The portal loads private files through signed links (cloud-api media-urls ->
POST /storage/sign, up to 15 min). Stateless links outlive a logout. A signer
may therefore bind its links to an opaque session handle (signing.py, `s`) and
end that handle at logout: from then on every link of the session answers 403
`sitzung_beendet`, on GET and HEAD. Links without a handle are unchanged.

Only the SHA-256 of a handle is stored, and only while a link signed before
the end could still be valid (MAX_TTL_SECONDS plus the clock skew). Within
that window POST /storage/sign also refuses the ended handle, so a late
signing call cannot reopen it. A handle must be fresh for each login; reusing
one after the window is the signer's error.
"""
from __future__ import annotations

import hashlib
import time
from typing import Optional

from sqlalchemy.orm import Session

from models import LinkSitzungEnde
from storage import signing

HALTEN_S = signing.MAX_TTL_SECONDS + signing._SKEW_SECONDS


def _hash(sitzung: str) -> str:
    return hashlib.sha256(sitzung.encode("utf-8")).hexdigest()


def beenden(db: Session, sitzung: str, durch: Optional[str], now: Optional[float] = None) -> bool:
    """End a session. True when it was open until now, False when it was
    already ended (idempotent; the first end time stays)."""
    if not signing.valid_sitzung(sitzung):
        raise ValueError("invalid session handle")
    t = time.time() if now is None else float(now)
    db.query(LinkSitzungEnde).filter(LinkSitzungEnde.beendet_am < t - HALTEN_S).delete(
        synchronize_session=False)
    h = _hash(sitzung)
    if db.get(LinkSitzungEnde, h) is not None:
        db.commit()
        return False
    db.add(LinkSitzungEnde(sitzung_hash=h, beendet_am=t, durch=(durch or "")[:120] or None))
    db.commit()
    return True


def beendet(db: Session, sitzung: Optional[str], now: Optional[float] = None) -> bool:
    """True when links bound to this handle must no longer open."""
    if not sitzung:
        return False
    row = db.get(LinkSitzungEnde, _hash(sitzung))
    if row is None:
        return False
    t = time.time() if now is None else float(now)
    return row.beendet_am >= t - HALTEN_S
