"""Derived files in the cache (variants, video frames, audio, PDF previews, GLBs).

#5290 (06.12.2026): a variant was written straight to its final path. A second
request during the write saw the file already there (`exists()`), still empty,
and got 200 with 0 bytes; Safari kept that answer for an hour.

Two rules for every cache file:
- `ready(path)`: only a non-empty file counts. An empty one is removed so the
  caller builds it again; it is never served.
- `atomic_target(path)`: build into a temp file beside the target (same
  folder, same suffix, so ffmpeg and PyMuPDF still pick the format from the
  name) and move it into place with os.replace. A reader sees the old state
  or the finished file, never a half one. Two concurrent builds may both do
  the work; the last os.replace wins with an equally complete file.
"""
from __future__ import annotations

import logging
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)

TMP_PREFIX = ".tmp-"


def derivative_prefixes(object_id: int, object_key: str | None) -> tuple[str, ...]:
    """Names of every cached derivative of one object, as file name prefixes.

    The single list of cache names: a new kind of derivative is added here, or
    it survives a replaced source (#6928)."""
    by_id = (f"oriented_{object_id}.", f"vidframe_{object_id}_", f"aud_{object_id}_")
    stem = Path(object_key).stem if object_key else ""
    if not stem:
        return by_id
    return by_id + (f"web_{stem}_", f"web_{stem}.", f"thumb_{stem}_", f"thumb_{stem}.",
                    f"pdfpreview_{stem}_", f"glb_{stem}_")


def drop_derivatives(obj) -> int:
    """Remove every cached derivative of `obj`; the next request renders from
    the current bytes. Returns how many files went. A file that cannot be
    removed keeps serving the old picture, so it is logged, never ignored."""
    from storage.service import generic_storage

    tenant = obj.tenant_id or "arkturian"
    prefixes = derivative_prefixes(obj.id, obj.object_key)
    removed = 0
    for folder in {generic_storage.webview_dir, generic_storage.webview_dir / tenant,
                   generic_storage.thumbnails_dir, generic_storage.thumbnails_dir / tenant}:
        try:
            # One pass: these folders hold tens of thousands of files.
            with os.scandir(folder) as entries:
                stale = [e.path for e in entries if e.name.startswith(prefixes)]
        except FileNotFoundError:
            continue  # no derivative was ever built there
        except OSError as exc:
            logger.warning("derivatives of object %s: folder %s not readable: %s", obj.id, folder, exc)
            continue
        for path in stale:
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                pass  # a parallel request was faster
            except OSError as exc:
                logger.warning("stale derivative of object %s not removed: %s: %s", obj.id, path, exc)
    return removed


def ready(path: Path) -> bool:
    """Is a finished, non-empty cache file there? An empty one is removed."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size > 0:
        return True
    path.unlink(missing_ok=True)
    return False


@contextmanager
def atomic_target(path: Path) -> Iterator[Path]:
    """Yield a temp path beside `path`; on success move it into place.

    The temp file is removed on any error and the error is passed on. An empty
    result is an error too: the cache never holds a 0-byte file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{TMP_PREFIX}{secrets.token_hex(6)}-{path.name}")
    try:
        yield tmp
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise OSError(f"cache build left no content for {path.name}")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
