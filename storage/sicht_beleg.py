"""Proof that a Drive view shows, right now, the space it was made for (#6799 M2).

A view is a read-only bindfs mount of one OpenCloud space. The root-owned
assignment (STORAGE_REFERENCE_VIEW_OWNERS_DIR) names its tenant and space, but
it says nothing about what is mounted at this moment. Whoever opens a source
file below a view asks here first, at registration and at every later read.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional

from fastapi import HTTPException

from storage import opencloud


def eingerichtet() -> bool:
    """Instances without assignments have no views of this kind to vouch for."""
    return bool(os.getenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR", "").strip())


def space_von(daten: dict) -> str:
    """The space part of an assignment's ``space_id`` ("<storage>$<space>")."""
    return str(daten.get("space_id") or "").partition("$")[2]


def _zuordnung(sicht: Path, mandanten: Iterable[Optional[str]]) -> Optional[dict]:
    """The trustworthy assignment of `sicht` to one of `mandanten`, whatever is mounted."""
    from storage import referenz_wurzeln  # imports storage.references
    try:
        daten = referenz_wurzeln.zuordnung(sicht)
    except HTTPException:
        return None
    return daten if space_von(daten) and daten["mandant"] in {m for m in mandanten if m} else None


def zuordnung_belegt(sicht: Path, mandanten: Iterable[Optional[str]]) -> Optional[dict]:
    """The assignment of `sicht` if it belongs to one of `mandanten` and is, right
    now, the read-only mount of its space; otherwise None."""
    daten = _zuordnung(sicht, mandanten)
    try:
        if (daten is None or not os.path.ismount(sicht) or not os.statvfs(sicht).f_flag & os.ST_RDONLY
                or opencloud.space_id(sicht) != space_von(daten)):
            return None
    except OSError:
        return None
    return daten


def belegt_fuer(sicht: Path, mandanten: Iterable[Optional[str]], space_id: Optional[str]) -> bool:
    """`sicht` is proven and still shows the space the object was registered from.
    An object without a recorded space has no proof of its origin: False."""
    daten = zuordnung_belegt(sicht, mandanten)
    return bool(space_id) and daten is not None and space_von(daten) == space_id


def nur_ausgehaengt(sicht: Path, mandanten: Iterable[Optional[str]], space_id: Optional[str]) -> bool:
    """The view is merely not mounted: its assignment still names the object's
    tenant and space. A missing or contradicting assignment is no outage."""
    daten = _zuordnung(sicht, mandanten)
    return (bool(space_id) and daten is not None and space_von(daten) == space_id
            and not os.path.ismount(sicht))
