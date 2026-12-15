"""The one unencrypted reference a private account may have (Projekt 67 / N4, #6762).

Uploads of private accounts are stored encrypted, and a reference cannot be
(storage.privat). Alex allowed one exception: a video from the Drive area
"Webseiten-Medien", which exists only when the customer chose to publish during
the customer start. Its stream and previews are then plain files in the storage;
the object itself stays private.

Which area that is says only the root-owned assignment of its view
(STORAGE_REFERENCE_VIEW_OWNERS_DIR): ``"zweck": "webseiten-medien"``, written by
FileSync's ``kundenbereich anlegen --zweck`` for a new area. No request and no key
can turn another area into one. Without the field everything stays refused.
"""
from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import Optional

from fastapi import HTTPException

from storage import drive_kennung, opencloud, referenz_wurzeln

ZWECK = "webseiten-medien"


def _zugeordnete_sicht(sicht: Path, zuordnung: dict) -> bool:
    """What is mounted at the view right now is the assigned space, read-only.

    ``zweck`` only says what the area was made for; a later wrong mount must
    not lend its files the right of this area (FileSync, ReviewCodex M2)."""
    space = str(zuordnung.get("space_id") or "").partition("$")[2]
    return (bool(space) and opencloud.space_id(sicht) == space
            and bool(os.statvfs(sicht).f_flag & os.ST_RDONLY))


def video_erlaubt(reference_path: Optional[str], mandant: Optional[str]) -> bool:
    """True for a video inside the "Webseiten-Medien" view of `mandant` (the
    caller's verified tenant). The reference roots are checked separately."""
    if not reference_path or not mandant:
        return False
    pfad = Path(reference_path)
    sicht = drive_kennung.sicht_von(pfad)
    if sicht is None or not os.path.ismount(sicht):
        return False
    try:
        if pfad.resolve(strict=True) != pfad or not pfad.is_file():
            return False  # a symlink or a detour could lead out of the area
        zuordnung = referenz_wurzeln.zuordnung(sicht)
        if zuordnung.get("zweck") != ZWECK or zuordnung["mandant"] != mandant:
            return False
        if not _zugeordnete_sicht(sicht, zuordnung):
            return False
    except (OSError, RuntimeError, HTTPException):
        return False
    return (mimetypes.guess_type(pfad.name)[0] or "").startswith("video/")
