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


def zuordnung_belegt(sicht: Path, mandanten: Iterable[Optional[str]],
                     space_id: Optional[str] = None) -> Optional[dict]:
    """The assignment of `sicht` if it is mounted read-only with the assigned
    space and belongs to one of `mandanten`; otherwise None. With `space_id` it
    must also still be that space."""
    from storage import referenz_wurzeln  # imports storage.references
    try:
        if not os.path.ismount(sicht) or not os.statvfs(sicht).f_flag & os.ST_RDONLY:
            return None
        daten = referenz_wurzeln.zuordnung(sicht)
        space = str(daten.get("space_id") or "").partition("$")[2]
        if not space or opencloud.space_id(sicht) != space or (space_id and space_id != space):
            return None
    except (OSError, HTTPException):
        return None
    return daten if daten["mandant"] in {m for m in mandanten if m} else None
