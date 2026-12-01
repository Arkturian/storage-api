"""The Config-API snapshot this instance's storage-api reads (#3646).

The account run (``konten_box.sh`` in config-api) places
``schnappschuss-storage-api.json`` in ``STORAGE_CONFIG_FAKTEN_DIR``
(default ``/var/lib/storage-api/config-fakten``), format
``{"format": 1, "dienst": "storage-api", "generation": …, "werte": {…}}``.
Programs only read it; changing a value is a commit in config-api.

The file is re-read whenever its mtime changes, so a new generation takes
effect without a restart.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

DIENST = "storage-api"
DEFAULT_DIR = "/var/lib/storage-api/config-fakten"


class SchnappschussFehlt(Exception):
    """No readable snapshot (missing, unreadable, wrong format)."""


class Schnappschuss:
    def __init__(self, pfad: Path):
        self._pfad = Path(pfad)
        self._mtime: Optional[float] = None
        self._werte: dict = {}

    @classmethod
    def from_env(cls) -> "Schnappschuss":
        d = os.getenv("STORAGE_CONFIG_FAKTEN_DIR", "").strip() or DEFAULT_DIR
        return cls(Path(d) / f"schnappschuss-{DIENST}.json")

    def werte(self) -> dict:
        try:
            mtime = self._pfad.stat().st_mtime
        except OSError as exc:
            raise SchnappschussFehlt(f"{type(exc).__name__}")
        if mtime != self._mtime:
            try:
                data = json.loads(self._pfad.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SchnappschussFehlt(f"{type(exc).__name__}")
            if not isinstance(data, dict) or data.get("format") != 1 or not isinstance(data.get("werte"), dict):
                raise SchnappschussFehlt("format")
            self._werte = data["werte"]
            self._mtime = mtime
        return self._werte


PRIVATE_KONTEN = "funktion.private_konten"


def private_konten_pruefen(snap: Schnappschuss) -> bool:
    """Whether uploads are checked for private accounts (Projekt 39 N1).

    Only an explicit ``aus`` switches the check off. A missing or unreadable
    snapshot, a missing value or an unknown one means "check": a gap in the
    configuration must never let a private account's upload through in
    plaintext.
    """
    try:
        wert = snap.werte().get(PRIVATE_KONTEN)
    except SchnappschussFehlt:
        return True
    return wert != "aus"
