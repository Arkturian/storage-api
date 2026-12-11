"""Reference roots of a tenant at runtime: the onboarding call (Projekt 67 / I7).

A new customer gets a Drive project space and a read-only bindfs view of it
(FileSync, I11). cloud-api's onboarding (I12) then registers that view as the
customer's reference root here, without a restart and without root rights:

  PUT    /storage/referenz-wurzeln/{mandant}   {"pfad": "/srv/opencloud-views/<binding>"}
  GET    /storage/referenz-wurzeln/{mandant}
  DELETE /storage/referenz-wurzeln/{mandant}?pfad=/srv/opencloud-views/<binding>

PUT and DELETE are idempotent (`geaendert` says whether the file changed).
The roots live in STORAGE_REFERENCE_ROOTS_DIR/<mandant>, one path per line;
storage.references reads that file on every call.

Who may call: a key with the route profile `referenz-wurzeln` (held by
cloud-api only) or a real admin. A path is accepted only if it is a mounted
directory (the view, not an empty folder before mounting; FileSync 4b879e5e),
free of symlinks, strictly below one of STORAGE_REFERENCE_ROOT_PARENTS, and
never a personal OpenCloud drive. Removing a root deletes no object; reads of
its references are refused until a root covers them again.
"""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from storage import references, route_profiles

logger = logging.getLogger(__name__)
router = APIRouter()


class WurzelAntrag(BaseModel):
    pfad: str


def _fehler(status: int, code: str, text: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": text, "code": code})


def _ausweis(request: Request, db: Session, current_user) -> str:
    """Audit label of an allowed caller; 403 otherwise. Keys of other profiles
    never get here (main.py's profile gate answers route_profile_denied)."""
    from storage.routes import _is_privileged_admin, _presented_tenant_key
    row = _presented_tenant_key(request, db)
    if row is not None and getattr(row, "route_profile", None) == route_profiles.REFERENZ_WURZELN:
        return f"profil:{route_profiles.REFERENZ_WURZELN}:{getattr(row, 'id', '?')}"
    if _is_privileged_admin(current_user, db):
        return "admin"
    raise _fehler(403, "nicht_berechtigt", "only the onboarding key or an admin manages reference roots")


def _datei(mandant: str) -> Path:
    if not references.TENANT_NAME_RE.fullmatch(mandant or ""):
        raise _fehler(422, "mandant_ungueltig", "tenant name not allowed")
    datei = references.roots_file(mandant)
    if datei is None:
        raise _fehler(503, "wurzel_verzeichnis_aus", "runtime reference roots are not configured here")
    return datei


def _eltern() -> List[Path]:
    eltern = []
    for teil in os.getenv("STORAGE_REFERENCE_ROOT_PARENTS", "").split(":"):
        teil = teil.strip()
        if teil:
            try:
                eltern.append(Path(teil).resolve(strict=True))
            except (OSError, RuntimeError):
                logger.warning("reference root parent %s not usable", teil)
    return eltern


def _form(pfad: str) -> Path:
    """Absolute and already normal (no "..", "//", trailing slash)."""
    if not pfad or not pfad.startswith("/") or os.path.normpath(pfad) != pfad or "\x00" in pfad:
        raise _fehler(422, "pfad_ungueltig", "pfad must be an absolute, normalised path")
    return Path(pfad)


def pfad_pruefen(pfad: str) -> Path:
    """The accepted root for `pfad`, or the HTTPException that refuses it."""
    p = _form(pfad)
    if references.is_personal_drive(p):
        raise _fehler(422, "persoenliches_laufwerk", "a personal drive is never a reference root")
    eltern = _eltern()
    if not eltern:
        raise _fehler(503, "wurzel_verzeichnis_aus", "no parent directories for reference roots are configured")
    if not any(e in p.parents for e in eltern):
        raise _fehler(422, "pfad_ausserhalb", "pfad is not below an allowed parent directory")
    try:
        echt = p.resolve(strict=True)
    except FileNotFoundError:
        raise _fehler(404, "pfad_fehlt", "pfad does not exist")
    except (OSError, RuntimeError):
        raise _fehler(404, "pfad_fehlt", "pfad is not readable for storage")
    if echt != p:
        raise _fehler(422, "pfad_ungueltig", "pfad contains a symlink")
    if references.is_personal_drive(echt):
        raise _fehler(422, "persoenliches_laufwerk", "a personal drive is never a reference root")
    if not echt.is_dir():
        raise _fehler(404, "pfad_fehlt", "pfad is not a directory")
    if not os.path.ismount(echt):
        raise _fehler(422, "keine_sicht", "pfad is not a mounted view")
    return echt


class _Sperre:
    """flock on the roots directory: two workers never rewrite one file at once."""

    def __init__(self, verzeichnis: Path):
        self._verzeichnis = verzeichnis
        self._fd: Optional[int] = None

    def __enter__(self):
        try:
            self._fd = os.open(self._verzeichnis, os.O_RDONLY)
        except OSError:
            raise _fehler(503, "wurzel_verzeichnis_aus", "the runtime roots directory is missing")
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        return False


def _schreiben(datei: Path, zeilen: List[str], mandant: str) -> None:
    if not zeilen:
        datei.unlink(missing_ok=True)
        return
    tmp = datei.with_name(f".{datei.name}.tmp")
    inhalt = f"# Referenzwurzeln für {mandant}, geschrieben von storage-api (referenz_wurzeln.py)\n"
    inhalt += "".join(z + "\n" for z in zeilen)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(inhalt)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)  # the umask must not decide; read_roots_file refuses group-writable files
        os.replace(tmp, datei)
    finally:
        if tmp.exists():
            tmp.unlink()


def _antwort(mandant: str, zeilen: List[str], geaendert: Optional[bool] = None) -> dict:
    out = {"mandant": mandant, "wurzeln": zeilen,
           "wirksam": [str(r) for r in references.reference_roots(mandant)]}
    if geaendert is not None:
        out["geaendert"] = geaendert
    return out


@router.get("/referenz-wurzeln/{mandant}")
def wurzeln_lesen(mandant: str, request: Request, db: Session = Depends(get_db),
                  current_user=Depends(get_current_user)):
    """Runtime roots of the tenant (`wurzeln`) and all roots in effect (`wirksam`)."""
    _ausweis(request, db, current_user)
    datei = _datei(mandant)
    return _antwort(mandant, references.read_roots_file(datei))


@router.put("/referenz-wurzeln/{mandant}")
def wurzel_setzen(mandant: str, antrag: WurzelAntrag, request: Request, db: Session = Depends(get_db),
                  current_user=Depends(get_current_user)):
    """Add one root (idempotent). Takes effect at once, no restart."""
    wer = _ausweis(request, db, current_user)
    datei = _datei(mandant)
    wurzel = str(pfad_pruefen(antrag.pfad))
    with _Sperre(datei.parent):
        zeilen = references.read_roots_file(datei)
        if wurzel in zeilen:
            return _antwort(mandant, zeilen, geaendert=False)
        zeilen = zeilen + [wurzel]
        _schreiben(datei, zeilen, mandant)
    logger.info("reference root added: tenant=%s path=%s by=%s", mandant, wurzel, wer)
    return _antwort(mandant, zeilen, geaendert=True)


@router.delete("/referenz-wurzeln/{mandant}")
def wurzel_entfernen(mandant: str, request: Request, pfad: str = Query(...), db: Session = Depends(get_db),
                     current_user=Depends(get_current_user)):
    """Remove one root (idempotent). The view may already be gone; objects stay."""
    wer = _ausweis(request, db, current_user)
    datei = _datei(mandant)
    wurzel = str(_form(pfad))
    with _Sperre(datei.parent):
        zeilen = references.read_roots_file(datei)
        if wurzel not in zeilen:
            return _antwort(mandant, zeilen, geaendert=False)
        zeilen = [z for z in zeilen if z != wurzel]
        _schreiben(datei, zeilen, mandant)
    logger.info("reference root removed: tenant=%s path=%s by=%s", mandant, wurzel, wer)
    return _antwort(mandant, zeilen, geaendert=True)
