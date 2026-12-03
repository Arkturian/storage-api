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
import re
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


# #4754: base of share_url, of the share links <base>/s/<token> and of the
# share-host redirect form. Config-API derives it (https://files.<portal_fqdn>)
# only once the instance's share host answers; without a value the key is
# missing from the snapshot (never ""), and the old variable keeps applying.
FREIGABE_ADRESSE = "storage.freigabe_adresse"
FREIGABE_ENV_ALT = "STORAGE_SHARE_BASE_URL"
_FREIGABE_RE = re.compile(r"^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:[0-9]{1,5})?$")
_snap: Optional[Schnappschuss] = None


def _shared() -> Schnappschuss:
    global _snap
    if _snap is None:
        _snap = Schnappschuss.from_env()
    return _snap


def freigabe_adresse(snap: Optional[Schnappschuss] = None) -> str:
    """The share host base, e.g. ``https://files.arkturian.com``, or "" (off).

    - Key in the snapshot: its value, if it is ``https://<host>[:port]``
      without path or trailing slash. Anything else is a Config-API error:
      logged and treated as off, so no link points at a wrong host.
    - Key missing, or no readable snapshot: ``STORAGE_SHARE_BASE_URL``
      (env_alt), trailing slash removed; empty means off.
    """
    s = snap if snap is not None else _shared()
    try:
        werte = s.werte()
    except SchnappschussFehlt:
        werte = {}
    if FREIGABE_ADRESSE in werte:
        wert = werte[FREIGABE_ADRESSE]
        if isinstance(wert, str) and _FREIGABE_RE.match(wert):
            return wert
        print(f"⚠️ config-fakten: {FREIGABE_ADRESSE} ungueltig ({type(wert).__name__}, Laenge "
              f"{len(wert) if isinstance(wert, str) else '-'}), Freigabe-Host aus", flush=True)
        return ""
    return os.getenv(FREIGABE_ENV_ALT, "").strip().rstrip("/")


# #4898: every host the share links of this instance may be opened under,
# e.g. the portal name and the customer's display name. New links keep using
# freigabe_adresse(); this list only lets older links work under a second
# name. Recognising a host is no rights gate, it only picks the redirect form
# (token and signature decide whether a link is valid), so a bad value can
# break a link but never open one.
FREIGABE_HOSTS = "storage.freigabe_hosts"


def _netloc(basis: str) -> str:
    return basis[len("https://"):]


def freigabe_hosts(snap: Optional[Schnappschuss] = None) -> frozenset:
    """Lower-case ``host[:port]`` of every recognised share host.

    Always contains the host of :func:`freigabe_adresse` (if any). With the
    key ``storage.freigabe_hosts`` (a list of ``https://<host>[:port]``) its
    hosts are added. A list with any malformed entry is a Config-API error:
    logged, and only the base host is recognised.
    """
    s = snap if snap is not None else _shared()
    basis = freigabe_adresse(s)
    hosts = {_netloc(basis).lower()} if basis else set()
    try:
        werte = s.werte()
    except SchnappschussFehlt:
        werte = {}
    if FREIGABE_HOSTS not in werte:
        return frozenset(hosts)
    liste = werte[FREIGABE_HOSTS]
    if not isinstance(liste, list) or not all(isinstance(w, str) and _FREIGABE_RE.match(w) for w in liste):
        print(f"⚠️ config-fakten: {FREIGABE_HOSTS} ungueltig ({type(liste).__name__}), nur die Freigabe-Adresse gilt",
              flush=True)
        return frozenset(hosts)
    return frozenset(hosts | {_netloc(w) for w in liste})


# #4899: browser origins allowed to call this storage-api cross-origin (the
# portal names of the instance). With the key the snapshot alone decides;
# without it (or without a readable snapshot) the old CORS_ORIGINS applies.
CORS_URSPRUENGE = "storage.cors_ursprunge"
_URSPRUNG_RE = re.compile(r"^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def cors_ursprunge(snap: Optional[Schnappschuss] = None) -> Optional[frozenset]:
    """The allowed origins from the snapshot, or None if the key is missing.

    Entries must be ``https://<host>`` in lower case, without path or port.
    A malformed entry is dropped and logged; a value that is not a list
    allows no foreign origin at all (same-origin calls are not affected).
    """
    s = snap if snap is not None else _shared()
    try:
        werte = s.werte()
    except SchnappschussFehlt:
        return None
    if CORS_URSPRUENGE not in werte:
        return None
    liste = werte[CORS_URSPRUENGE]
    if not isinstance(liste, list):
        print(f"⚠️ config-fakten: {CORS_URSPRUENGE} ist keine Liste ({type(liste).__name__}), kein fremder Ursprung",
              flush=True)
        return frozenset()
    gut = frozenset(w for w in liste if isinstance(w, str) and _URSPRUNG_RE.match(w))
    if len(gut) != len(liste):
        print(f"⚠️ config-fakten: {CORS_URSPRUENGE}: {len(liste) - len(gut)} ungueltige(r) Eintrag/Eintraege verworfen",
              flush=True)
    return gut
