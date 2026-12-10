"""#5611: collections that only one key profile may write.

`pdf-themes` holds the PDF themes of an instance (#5605, Cloud aad2d093). What
lies there changes how the customer's documents look to the outside, so only
a key of the profile pdf-themes-schreiber writes it (the MCP gateway gives that
key only to callers with storage:pdf-themes:schreiben, AuthAPI 7049). Every
other key, the master key included, is refused (403 collection_reserved).
markdown-api reads the collection with a key of the profile pdf-themes-leser.

All write paths ask this module: the five upload routes, PATCH of an object,
any changing call on an object of the collection, and bulk-delete.
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

from storage import route_profiles

# collection_id -> (writer profile, reader profile)
RESERVIERT = {
    "pdf-themes": (route_profiles.PDF_THEMES_SCHREIBER, route_profiles.PDF_THEMES_LESER),
}
NAMEN = frozenset(RESERVIERT)
_SCHREIBER = {w: name for name, (w, _l) in RESERVIERT.items()}
_LESER = {l: name for name, (_w, l) in RESERVIERT.items()}


def reserviert(collection_id: Optional[str]) -> bool:
    return (collection_id or "").strip() in RESERVIERT


def schreibt(profile: Optional[str]) -> Optional[str]:
    """The collection a writer profile writes, or None."""
    return _SCHREIBER.get(profile or "")


def liest(profile: Optional[str]) -> Optional[str]:
    """The collection a reader or writer profile reads, or None."""
    return _LESER.get(profile or "") or _SCHREIBER.get(profile or "")


def _verweigert(error: str) -> HTTPException:
    return HTTPException(status_code=403, detail={"error": error, "code": "collection_reserved"})


def ziel_pruefen(collection_id: Optional[str], profile: Optional[str]) -> None:
    """Writing into collection_id with a key of `profile`. 403 when not allowed."""
    target = (collection_id or "").strip() or None
    own = schreibt(profile)
    if own is not None:
        if target != own:
            raise _verweigert(f"this key writes only into the collection {own}")
        return
    if target in RESERVIERT:
        raise _verweigert(f"the collection {target} is written only by its own key")


def objekt_pruefen(obj, profile: Optional[str]) -> None:
    """A changing call on `obj` with a key of `profile`. 403 when not allowed."""
    current = (getattr(obj, "collection_id", None) or "").strip() or None
    own = schreibt(profile)
    if own is not None:
        if current != own:
            raise _verweigert(f"this key changes only objects of the collection {own}")
        return
    if current in RESERVIERT:
        raise _verweigert(f"objects of the collection {current} are changed only by its own key")
