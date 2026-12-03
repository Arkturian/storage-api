"""Which browser origins may call this storage-api cross-origin (#4899).

The list comes from the Config-API snapshot (``storage.cors_ursprunge``: the
portal names of the instance, e.g. the portal and the customer's display
name). With the key the snapshot alone decides. Without it the old variable
``CORS_ORIGINS`` (settings.CORS_ORIGINS) applies, as before. The snapshot is
re-read when it changes, so a new list takes effect without a restart.
"""
from __future__ import annotations

from typing import Callable, Optional, Sequence

from starlette.middleware.cors import CORSMiddleware


class UrsprungsPruefung:
    """Decides per request whether an Origin is allowed."""

    def __init__(self, aus_schnappschuss: Callable[[], Optional[frozenset]], alt: Sequence[str]):
        self._aus_schnappschuss = aus_schnappschuss
        self._alt = list(alt or [])

    def erlaubt(self, origin: Optional[str]) -> bool:
        if not origin:
            return False
        liste = self._aus_schnappschuss()
        if liste is not None:
            return origin in liste
        return "*" in self._alt or origin in self._alt


def standard_pruefung() -> UrsprungsPruefung:
    from config import settings
    from storage.config_fakten import cors_ursprunge

    return UrsprungsPruefung(cors_ursprunge, settings.CORS_ORIGINS)


class UrsprungsCORSMiddleware(CORSMiddleware):
    """Starlette's CORSMiddleware, with the origin check asked per request.

    Built without a fixed origin list, so it never answers ``*`` and always
    mirrors only an allowed Origin (with ``Vary: Origin``).
    """

    def __init__(self, app, *, pruefung: UrsprungsPruefung, **kwargs):
        kwargs.pop("allow_origins", None)
        kwargs.pop("allow_origin_regex", None)
        super().__init__(app, allow_origins=(), **kwargs)
        self._pruefung = pruefung

    def is_allowed_origin(self, origin: str) -> bool:
        return self._pruefung.erlaubt(origin)
