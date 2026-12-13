"""Find an OpenCloud file by its id inside one view (#6443, #6320).

OpenCloud keeps its node id in the extended attribute ``user.oc.id``; the id
survives a rename or a move inside the space. A reference object under a view
(``OPENCLOUD_VIEWS_ROOT/<binding>``) stores that id, so it can follow its file.

The fast path costs one getxattr: the file still lies where the object points.
Only when it does not, the view is walked once and the whole id → path table
is kept for a short while. Every lookup in that view shares it, also the
unsuccessful ones: a dead public link cannot start a walk per request.

The search never leaves the view. A view is one customer's area with one
visibility; following a file into another view could publish something private.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from storage import opencloud

logger = logging.getLogger(__name__)

# How long one table answers. A slow walk is kept longer, so that searching a
# view takes at most about a tenth of the time.
_MIN_HALTBAR_S = 15.0
_FAKTOR_DAUER = 10.0


@dataclass
class Fund:
    path: Optional[Path] = None
    # False: the view could not be read completely, "not found" proves nothing.
    vollstaendig: bool = True


@dataclass
class _Tabelle:
    pfade: Dict[str, Path] = field(default_factory=dict)
    vollstaendig: bool = False
    gilt_bis: float = 0.0


def sicht_von(path: Path) -> Optional[Path]:
    """The view root a path lies strictly below, or None (other folders have no ids to follow)."""
    wurzel = opencloud.views_root()
    try:
        teile = path.relative_to(wurzel).parts
    except ValueError:
        return None
    if len(teile) < 2 or ".." in teile:
        return None
    return wurzel / teile[0]


class KennungSuche:
    """id → path per view, one walk at a time per view."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._sperren: Dict[Path, threading.Lock] = {}
        self._tabellen: Dict[Path, _Tabelle] = {}

    def vergessen(self, sicht: Optional[Path] = None) -> None:
        """Drop the table of one view (or all): the next lookup reads it again."""
        with self._lock:
            if sicht is None:
                self._tabellen.clear()
            else:
                self._tabellen.pop(sicht, None)

    def finden(self, sicht: Path, kennung: str) -> Fund:
        with self._lock:
            sperre = self._sperren.setdefault(sicht, threading.Lock())
        with sperre:
            tab = self._tabellen.get(sicht)
            if tab is None or tab.gilt_bis <= self._clock():
                tab = self._lesen(sicht)
                with self._lock:
                    self._tabellen[sicht] = tab
        path = tab.pfade.get(kennung)
        if path is None:
            return Fund(None, tab.vollstaendig)
        if opencloud.file_id(path) == kennung:
            return Fund(path, tab.vollstaendig)
        # Moved again since the walk: the table is out of date for this file,
        # so it proves nothing. The next table answers.
        return Fund(None, False)

    def _lesen(self, sicht: Path) -> _Tabelle:
        start = self._clock()
        fehler: List[str] = []
        pfade: Dict[str, Path] = {}
        for p in opencloud.iter_files(sicht, fehler):
            kennung = opencloud.file_id(p)
            if kennung:
                pfade.setdefault(kennung, p)
        ende = self._clock()
        if fehler:
            logger.warning("view %s not read completely: %d errors, first: %s", sicht, len(fehler), fehler[0])
        return _Tabelle(pfade, not fehler, ende + max(_MIN_HALTBAR_S, _FAKTOR_DAUER * (ende - start)))


suche = KennungSuche()
