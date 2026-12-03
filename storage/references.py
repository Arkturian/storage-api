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

Without a file id a moved file looks the same as a deleted one; that is a
known limit. OpenCloud objects (#2810) keep their own logic in
``storage.opencloud`` (they follow a move through the file id).

Which paths may be read at all is decided by the caller's ``resolve``
(``routes._reference_path_at_read``: allowed roots, symlink check).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from storage import opencloud
from storage.opencloud import STATE_MISSING, STATE_OK, _sha256_of, invalidate_derivatives, is_opencloud_object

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

def _resolve_roots(parts) -> list:
    roots = []
    for part in parts:
        part = part.strip()
        if part:
            try:
                roots.append(Path(part).resolve())
            except (OSError, RuntimeError):
                continue
    return roots


def reference_roots(tenant: Optional[str] = None) -> list:
    """Admin roots (tenant=None) or the roots one tenant key may use."""
    if tenant is None:
        return _resolve_roots(os.getenv("STORAGE_REFERENCE_ROOTS", "").split(":"))
    mine = []
    for entry in os.getenv("STORAGE_REFERENCE_TENANT_ROOTS", "").split(";"):
        name, sep, path = entry.partition("=")
        if sep and name.strip() == tenant:
            mine.append(path)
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
    try:
        real = Path(obj.reference_path).resolve(strict=True)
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
    """The allowed root the stored (unresolved) path lies under, if any."""
    stored = Path(obj.reference_path)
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
    unreadable: bool = False
    refused: bool = False
    root_unavailable: bool = False


def is_path_reference(obj) -> bool:
    """A reference by absolute path that is not an OpenCloud object.

    A relative reference_path is only a label of copy-mode sync scripts."""
    path = getattr(obj, "reference_path", None)
    return (getattr(obj, "storage_mode", None) == "reference" and bool(path)
            and Path(path).is_absolute() and not is_opencloud_object(obj))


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
    if commit:
        db.commit()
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


def check(obj, db, *, resolve: Callable[[object], Optional[Path]], now: Optional[Clock] = None,
          commit: bool = True, mark_missing: bool = False) -> CheckResult:
    """Bring a path reference in line with its file. See the module docstring."""
    res = CheckResult()
    if not is_path_reference(obj):
        return res
    now = now or _utcnow
    stored = Path(obj.reference_path)
    real = resolve(obj)
    if real is None:
        state = _probe(stored)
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
    dirty = False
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
    invalidate_derivatives(obj)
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
