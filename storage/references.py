"""Path references: files registered in place, never copied (#4561).

A reference object (``storage_mode="reference"`` with an absolute
``reference_path``) points at a file on this machine. The file may change,
move or vanish behind storage's back. This module keeps the object honest:

* At registration it records a baseline: mtime, size, ``reference_state="ok"``.
* At every read (``check``) a ``stat`` compares the file with the baseline.
  Changed mtime or size recomputes the sha256; different bytes drop cached
  derivatives (thumbnails, previews) and stamp ``reference_changed_at``.
* A file that is gone answers 410 ``reference_missing`` at the media endpoint.
  Only the check run (``scripts/reference_check.py``) writes
  ``reference_state="missing"``, and only when the file's root is present and
  not empty: an unmounted share looks exactly like a deleted file. When the
  file comes back the state returns to ``ok`` (``restored``). An object is
  never deleted here.
* A file storage may not read (EACCES) is ``unreadable``: an error of this
  read, never a state change.

* A file in an OpenCloud view carries an id (``user.oc.id``) that survives a
  rename or a move. The object keeps it (``opencloud_file_id``) and follows its
  file inside that view (#6443, ``storage.drive_kennung``). There the id
  decides, not the path: another file under the old name is not this object's.
  Elsewhere (shares, sync folders) a moved file looks like a deleted one.

Objects the folder sync registered (#2810, ``storage.opencloud``) are read the
same way; the sync itself only adds, updates and marks them missing.

Which paths may be read at all is decided by the caller's ``resolve``
(``routes._reference_path_at_read``: allowed roots, symlink check).
"""
from __future__ import annotations

import logging
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from storage import drive_kennung, opencloud, sicht_beleg
from storage.cache_files import drop_derivatives
from storage.opencloud import STATE_MISSING, STATE_OK, _sha256_of

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


# --- allowed roots ----------------------------------------------------------------
# Reference mode registers a file that already sits on THIS machine and serves
# it to the object's owner. Without a fence any key could register storage.db
# or a secret and download it. A real admin may use STORAGE_REFERENCE_ROOTS
# (colon-separated), a tenant key only its own entries in
# STORAGE_REFERENCE_TENANT_ROOTS ("tenant=/path;tenant=/p2").
#
# No roots in the code (#4561): an instance without these variables has
# reference mode switched off (403 reference_forbidden). arkserver sets its
# operator paths in storage-api.service.d/70-reference-roots-4561.conf; a
# customer instance gets its tenant roots from the control host's
# ~/agentos-tenants/<instance>/storage-referenzen.yaml through the customer
# run, only while the Config-API function storage_referenzen is on.

def personal_drives_root() -> Path:
    """OpenCloud's personal drives (``…/storage/users/users``). Never a root
    (concept 5939, rule 8): a customer's whole private drive must not become
    readable through storage, whatever the configuration says."""
    return opencloud.projects_root().parent / "users"


def is_personal_drive(path: Path) -> bool:
    drives = personal_drives_root()
    return path == drives or drives in path.parents


def _resolve_roots(parts) -> list:
    roots = []
    for part in parts:
        part = part.strip()
        if part:
            try:
                root = Path(part).resolve()
            except (OSError, RuntimeError):
                continue
            if is_personal_drive(root):
                logger.warning("reference root %s is a personal OpenCloud drive — ignored", root)
                continue
            roots.append(root)
    return roots


# --- tenant roots at runtime (Projekt 67 / I7) ------------------------------------
# STORAGE_REFERENCE_ROOTS_DIR names a directory with one file per tenant
# (file name = tenant, one absolute path per line, "#" comments). It is read on
# every call, so a new customer needs no restart. storage/referenz_wurzeln.py
# writes it (onboarding route); a file group or others may write is ignored.
TENANT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}")


def roots_dir() -> Optional[Path]:
    raw = os.getenv("STORAGE_REFERENCE_ROOTS_DIR", "").strip()
    return Path(raw) if raw else None


def roots_file(tenant: str) -> Optional[Path]:
    """The runtime roots file of `tenant`, or None (dir off or name not allowed)."""
    d = roots_dir()
    if d is None or not TENANT_NAME_RE.fullmatch(tenant or ""):
        return None
    return d / tenant


def read_roots_file(path: Path) -> list:
    """The raw lines (paths) of one roots file; [] if absent. A file that
    group or others may write is refused: it would let anyone with that
    write right widen what storage serves."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("reference roots file %s not readable: %s", path, exc)
        return []
    if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022:
        logger.warning("reference roots file %s ignored (not a regular file or writable by others)", path)
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("reference roots file %s not readable: %s", path, exc)
        return []
    lines = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and Path(line).is_absolute():
            lines.append(line)
    return lines


def reference_roots(tenant: Optional[str] = None) -> list:
    """Admin roots (tenant=None) or the roots one tenant key may use."""
    if tenant is None:
        return _resolve_roots(os.getenv("STORAGE_REFERENCE_ROOTS", "").split(":"))
    mine = []
    for entry in os.getenv("STORAGE_REFERENCE_TENANT_ROOTS", "").split(";"):
        name, sep, path = entry.partition("=")
        if sep and name.strip() == tenant:
            mine.append(path)
    f = roots_file(tenant) if tenant else None
    if f is not None:
        mine += read_roots_file(f)
    return _resolve_roots(mine)


def read_roots_for(obj) -> list:
    """Roots a stored reference may resolve into when it is READ: the operator
    roots, the roots of the object's tenant and of its origin tenant (the
    caller behind the MCP gateway, #3811/#4561) and the OpenCloud roots (#2810)."""
    roots = reference_roots() + reference_roots(getattr(obj, "tenant_id", None) or "")
    origin = getattr(obj, "origin_tenant", None)
    if origin and origin != getattr(obj, "tenant_id", None):
        roots += reference_roots(origin)
    return roots + [opencloud.views_root(), opencloud.projects_root()]


def _mandanten(obj) -> tuple:
    return getattr(obj, "tenant_id", None), getattr(obj, "origin_tenant", None)


def bind_space(obj) -> bool:
    """Record, at registration only, the space an object below a view comes from,
    with or without an OpenCloud id of its file (#6799). Reading compares with
    it and never fills it in later. False if the view is not proven."""
    sicht = drive_kennung.sicht_von(Path(obj.reference_path))
    if sicht is None or not sicht_beleg.eingerichtet():
        return True
    daten = sicht_beleg.zuordnung_belegt(sicht, _mandanten(obj))
    obj.opencloud_space_id = sicht_beleg.space_von(daten) if daten is not None else None
    return daten is not None


def view_vouched(obj) -> bool:
    """False if the object's Drive view is not, right now, the read-only mount of
    the space it was assigned (#6799 M2). True for references outside the views."""
    sicht = drive_kennung.sicht_von(Path(obj.reference_path))
    if sicht is None or not sicht_beleg.eingerichtet():
        return True
    if sicht_beleg.belegt_fuer(sicht, _mandanten(obj), getattr(obj, "opencloud_space_id", None)):
        return True
    logger.warning("view %s of reference object %s is not the read-only mount of its space — not read",
                   sicht.name, getattr(obj, "id", "?"))
    return False


def locate(obj) -> drive_kennung.Fund:
    """Where the object's file lies now (not yet checked against the roots).

    Without an id that is the stored path. With one it is the file that carries
    the id: at the stored path, else wherever it went inside the same view."""
    stored = Path(obj.reference_path)
    kennung = getattr(obj, "opencloud_file_id", None)
    if not kennung or opencloud.file_id(stored) == kennung:
        return drive_kennung.Fund(stored)
    sicht = drive_kennung.sicht_von(stored)
    if sicht is None:
        return drive_kennung.Fund(None)
    return drive_kennung.suche.finden(sicht, kennung)


def path_at_read(obj) -> Optional[Path]:
    """The real file behind obj.reference_path, or None (#3043, Befund 116).

    The roots were checked only at upload. A registered file later replaced by
    a symlink (the roots include writable sync folders) made /media serve any
    file www-data can read: storage.db, .env, other tenants' media. Resolve
    now, require a regular file inside an allowed root, and hand back the
    RESOLVED path so the response opens the checked file, not the link."""
    # A relative reference_path is only a label (copy-mode sync scripts key
    # their manifest by it); resolving it would depend on the service's cwd.
    if not obj.reference_path or not Path(obj.reference_path).is_absolute():
        return None
    if not view_vouched(obj):
        return None
    found = locate(obj).path
    if found is None:
        return None
    try:
        real = found.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        if not real.is_file():
            return None
    except OSError:
        return None
    for root in read_roots_for(obj):
        if real == root or root in real.parents:
            return real
    logger.warning("reference_path of object %s resolves outside the allowed roots — refused",
                   getattr(obj, "id", "?"))
    return None


def root_of(obj) -> Optional[Path]:
    """The allowed root the stored (unresolved) path lies under, if any.

    Under the OpenCloud views it is the single view: their common parent is
    never empty, so it says nothing about one view that is not mounted."""
    stored = Path(obj.reference_path)
    sicht = drive_kennung.sicht_von(stored)
    if sicht is not None:
        return sicht
    for root in read_roots_for(obj):
        if stored == root or root in stored.parents:
            return root
    return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class CheckResult:
    path: Optional[Path] = None
    changed: bool = False
    missing: bool = False
    restored: bool = False
    moved: bool = False
    unreadable: bool = False
    refused: bool = False
    root_unavailable: bool = False


def is_path_reference(obj) -> bool:
    """A reference by absolute path, with or without an OpenCloud id.

    A relative reference_path is only a label of copy-mode sync scripts."""
    path = getattr(obj, "reference_path", None)
    return (getattr(obj, "storage_mode", None) == "reference" and bool(path)
            and Path(path).is_absolute())


def record_baseline(obj, db, *, commit: bool = True) -> bool:
    """Store mtime and size of a freshly registered reference. False if the file cannot be stat'ed."""
    if not is_path_reference(obj):
        return False
    try:
        st = Path(obj.reference_path).stat()
    except OSError as exc:
        logger.warning("reference baseline for object %s not recorded: %s", getattr(obj, "id", "?"), exc)
        return False
    obj.reference_mtime_ns = st.st_mtime_ns
    obj.reference_size = st.st_size
    obj.reference_state = STATE_OK
    remember_id(obj)
    if not bind_space(obj):
        logger.warning("reference object %s: its view is not proven, it will not be read", getattr(obj, "id", "?"))
    if commit:
        db.commit()
    return True


def remember_id(obj) -> bool:
    """Bind a reference under a view to the OpenCloud id of its file. True if it was bound now."""
    if getattr(obj, "opencloud_file_id", None):
        return False
    stored = Path(obj.reference_path)
    sicht = drive_kennung.sicht_von(stored)
    kennung = opencloud.file_id(stored) if sicht is not None else None
    if not kennung:
        return False
    obj.opencloud_file_id = kennung
    if not sicht_beleg.eingerichtet():   # otherwise bind_space() recorded it, or nothing may
        obj.opencloud_space_id = opencloud.space_id(sicht)
    return True


def _probe(path: Path) -> str:
    """'gone', 'unreadable' or 'present' for the stored path (no root check here)."""
    try:
        path.stat()
    except FileNotFoundError:
        return "gone"
    except NotADirectoryError:
        return "gone"
    except PermissionError:
        return "unreadable"
    except OSError:
        return "unreadable"
    return "present"


def _absence(obj) -> str:
    """Why path_at_read found nothing: 'gone', 'unreadable' or 'present' (but refused).

    With an id only the id counts: a different file at the stored path is not
    this object's, and an incompletely read view proves no deletion."""
    stored = Path(obj.reference_path)
    if not getattr(obj, "opencloud_file_id", None):
        return _probe(stored)
    found = locate(obj)
    if found.path is not None:
        return _probe(found.path)
    if not found.vollstaendig or _probe(stored) == "unreadable":
        return "unreadable"
    return "gone"


def check(obj, db, *, resolve: Callable[[object], Optional[Path]], now: Optional[Clock] = None,
          commit: bool = True, mark_missing: bool = False) -> CheckResult:
    """Bring a path reference in line with its file. See the module docstring."""
    res = CheckResult()
    if not is_path_reference(obj):
        return res
    now = now or _utcnow
    stored = Path(obj.reference_path)
    if not view_vouched(obj):
        # Not the files this object was registered from: no read, no verdict.
        res.root_unavailable = True
        return res
    real = resolve(obj)
    if real is None:
        state = _absence(obj)
        if state == "gone":
            root = root_of(obj)
            if root is None or not root_present(root):
                # An unmounted share or a vanished root is not a deleted file.
                res.root_unavailable = True
                return res
            res.missing = True
            if mark_missing and getattr(obj, "reference_state", None) != STATE_MISSING:
                obj.reference_state = STATE_MISSING
                if commit:
                    db.commit()
        elif state == "unreadable":
            res.unreadable = True
        else:
            # Present but refused by the roots (moved out of them, a symlink, not a regular file).
            res.refused = True
        return res
    try:
        st = real.stat()
    except PermissionError:
        res.unreadable = True
        return res
    except OSError:
        res.missing = True
        return res

    was_missing = getattr(obj, "reference_state", None) == STATE_MISSING
    dirty = remember_id(obj)
    if getattr(obj, "opencloud_file_id", None) and opencloud.file_id(stored) != obj.opencloud_file_id:
        # Renamed or moved inside its view: same object, same link. The shown
        # name follows only if it was the file's name, not one the caller chose.
        if obj.original_filename == stored.name:
            obj.original_filename = real.name
        obj.reference_path = str(real)
        res.moved = dirty = True
        logger.info("reference object %s followed its file inside the view", getattr(obj, "id", "?"))
    if obj.reference_mtime_ns is None or obj.reference_size is None:
        # Registered before #4561: take the baseline. Hash only if the size
        # already disagrees with the registration (cheap for large legacy files).
        if obj.file_size_bytes is not None and st.st_size != obj.file_size_bytes:
            res.changed = _rehash(obj, real, st, now)
        obj.reference_mtime_ns, obj.reference_size = st.st_mtime_ns, st.st_size
        dirty = True
    elif (st.st_mtime_ns, st.st_size) != (obj.reference_mtime_ns, obj.reference_size):
        try:
            res.changed = _rehash(obj, real, st, now)
        except PermissionError:
            res.unreadable = True
            return res
        obj.reference_mtime_ns, obj.reference_size = st.st_mtime_ns, st.st_size
        dirty = True
    if was_missing:
        res.restored = True
    if getattr(obj, "reference_state", None) != STATE_OK:
        obj.reference_state = STATE_OK
        dirty = True
    if commit and dirty:
        db.commit()
    res.path = real
    return res


def _rehash(obj, real: Path, st, now: Clock) -> bool:
    checksum = _sha256_of(real)
    if checksum == obj.checksum and st.st_size == obj.file_size_bytes:
        return False  # touched, same bytes
    drop_derivatives(obj)
    obj.checksum = checksum
    obj.file_size_bytes = st.st_size
    obj.reference_changed_at = now()
    logger.info("reference object %s changed on disk (%s)", getattr(obj, "id", "?"), real)
    return True


def root_present(root: Path) -> bool:
    """A root the check run may judge: an existing directory with at least one entry.

    An unmounted share leaves an empty mount point; its files would all look
    deleted."""
    try:
        return root.is_dir() and any(root.iterdir())
    except OSError:
        return False


# --- streams of a reference (Projekt 67 / I7) ---------------------------------------
@dataclass
class StreamSource:
    blocked: bool = False      # the HLS of this object must not be served
    changed: bool = False      # file differs from the baseline or moved: run check() soon
    path: Optional[Path] = None


def source_for_stream(obj) -> StreamSource:
    """Cheap per-request look at the source of a reference's HLS (nginx asks for
    every segment). Blocked: marked missing, deleted under a present root, or
    no longer inside the allowed roots (moved out, replaced by a symlink). Not
    blocked: an unmounted root and EACCES — like the check run, an error of
    this read is never taken for a deleted file. Never hashes, never writes."""
    res = StreamSource()
    if getattr(obj, "storage_mode", None) not in ("reference", "upstream"):
        return res
    if getattr(obj, "reference_state", None) == STATE_MISSING:   # also: out of its album (#6448)
        res.blocked = True
        return res
    if not is_path_reference(obj):
        return res
    if not view_vouched(obj):
        # Merely unmounted: the finished stream stays, as for every root. Anything
        # else (other space, writable, assignment gone or changed) blocks it.
        res.blocked = not sicht_beleg.nur_ausgehaengt(
            drive_kennung.sicht_von(Path(obj.reference_path)), _mandanten(obj), getattr(obj, "opencloud_space_id", None))
        return res
    real = path_at_read(obj)
    if real is None:
        state = _absence(obj)
        if state == "gone":
            root = root_of(obj)
            res.blocked = root is not None and root_present(root)
        elif state == "present":
            res.blocked = True
        return res
    res.path = real
    try:
        st = real.stat()
    except OSError:
        return res
    if obj.reference_mtime_ns is not None and obj.reference_size is not None:
        res.changed = (st.st_mtime_ns, st.st_size) != (obj.reference_mtime_ns, obj.reference_size)
    kennung = getattr(obj, "opencloud_file_id", None)
    if kennung and opencloud.file_id(Path(obj.reference_path)) != kennung:
        res.changed = True  # moved: check() stores the new path
    return res


def renew_hls_if_changed(obj, res: "CheckResult") -> bool:
    """New bytes in a referenced video: transcode again from the checked file.
    The old HLS stays playable until the new one is complete."""
    if not (res.changed and res.path is not None):
        return False
    if not (getattr(obj, "mime_type", None) or "").startswith("video/"):
        return False
    from storage.transcoding_helper import enqueue_transcoding
    queued = enqueue_transcoding(obj.id, res.path)
    if queued:
        logger.info("reference object %s changed: HLS queued again", obj.id)
    return queued


# A stream that notices a changed file (source_for_stream) brings the object
# in line after the response (hls_zugang). One run per object at a time, and
# the same file state at most once per cool-down: nginx asks for every
# segment, and an unreadable file would otherwise be re-hashed on each.
_REFRESH_COOLDOWN_S = 600
_refresh_lock = threading.Lock()
_refresh_running: set = set()
_refresh_done: dict = {}


def refresh_after_stream(obj_id: int, state: tuple, *, session_factory=None,
                         clock: Callable[[], float] = time.monotonic) -> Optional[CheckResult]:
    """check() one reference whose file looked changed while streaming; renew
    its HLS if the bytes are new. None if skipped (already running or done)."""
    now = clock()
    key = (obj_id, state)
    with _refresh_lock:
        if obj_id in _refresh_running or _refresh_done.get(key, 0) > now:
            return None
        _refresh_running.add(obj_id)
        if len(_refresh_done) > 5000:
            _refresh_done.clear()
    try:
        if session_factory is None:
            from database import SessionLocal as session_factory
        from models import StorageObject
        db = session_factory()
        try:
            obj = db.get(StorageObject, obj_id)
            if obj is None:
                return None
            res = check(obj, db, resolve=path_at_read)
            renew_hls_if_changed(obj, res)
            return res
        finally:
            db.close()
    except Exception:
        logger.exception("refresh of reference object %s after stream failed", obj_id)
        raise
    finally:
        with _refresh_lock:
            _refresh_running.discard(obj_id)
            _refresh_done[key] = clock() + _REFRESH_COOLDOWN_S
