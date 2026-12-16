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
from pathlib import Path
from typing import Optional

from storage import drive_kennung, sicht_beleg

ZWECK = "webseiten-medien"


def zugelassen(obj) -> bool:
    """True if `obj` is such a registered reference and still comes from its area.

    Asked when an agent of a private account wants to show it in a post (#6956).
    Nothing on the object says this: a private agent also has plain files from
    before the account became private. So the view is proven again, for the
    tenant and the space recorded when the object was registered."""
    metadaten = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
    if (obj.storage_mode != "reference" or not obj.reference_path or obj.encrypted or obj.is_public
            or not metadaten.get("private_media") or not (obj.mime_type or "").startswith("video/")):
        return False
    sicht = drive_kennung.sicht_von(Path(obj.reference_path))
    zuordnung = sicht_beleg.zuordnung_belegt(sicht, [obj.origin_tenant]) if sicht is not None else None
    return (zuordnung is not None and zuordnung.get("zweck") == ZWECK
            and sicht_beleg.space_von(zuordnung) == obj.opencloud_space_id)


def video_erlaubt(reference_path: Optional[str], mandant: Optional[str]) -> bool:
    """True for a video inside the "Webseiten-Medien" view of `mandant` (the
    caller's verified tenant). The reference roots are checked separately."""
    if not reference_path or not mandant:
        return False
    pfad = Path(reference_path)
    sicht = drive_kennung.sicht_von(pfad)
    if sicht is None:
        return False
    try:
        if pfad.resolve(strict=True) != pfad or not pfad.is_file():
            return False  # a symlink or a detour could lead out of the area
    except (OSError, RuntimeError):
        return False
    # ``zweck`` says what the area was made for, the proof what is mounted there.
    zuordnung = sicht_beleg.zuordnung_belegt(sicht, [mandant])
    if zuordnung is None or zuordnung.get("zweck") != ZWECK:
        return False
    return (mimetypes.guess_type(pfad.name)[0] or "").startswith("video/")
