#!/usr/bin/env python3
"""Remove cached image variants that are larger than their original (#5429).

Until 07.12.2026 a size limit (variant medium/large/thumbnail, or width/height
alone) also enlarged small images. The variant file name carries the limit,
not the real size, so such enlarged files would keep being served. This
script deletes exactly those: a `web_<stem>_<edge>e…` file whose long edge is
larger than the original's. It is only cache; the next request rebuilds the
variant (atomically, #5290) at the original size.

Only file headers are read. Original sizes come from storage.db (width,
height), else from the header of the source file; without either the file is
left alone and counted.

    python3 scripts/purge_upscaled_variants.py --db /var/lib/storage-api/storage.db \
        --upload-dir /mnt/backup-disk/uploads/storage            # counts only
    ... --apply                                                  # deletes
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

from PIL import Image

NAME = re.compile(r"^web_(?P<stem>.+)_(?P<edge>\d+)e")


def header_size(path: Path) -> Optional[Tuple[int, int]]:
    """(w, h) from the image header, None when it cannot be read."""
    try:
        with Image.open(path) as im:
            return im.size
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def load_originals(db: Path) -> Dict[Tuple[str, str], Tuple[str, Optional[int], Optional[int]]]:
    """(tenant, stem) -> (object_key, width, height) for image objects."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT tenant_id, object_key, width, height FROM storage_objects "
            "WHERE mime_type LIKE 'image/%' AND object_key IS NOT NULL").fetchall()
    finally:
        con.close()
    out = {}
    for tenant, key, w, h in rows:
        out[(tenant or "arkturian", Path(key).stem)] = (key, w, h)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--upload-dir", required=True, type=Path)
    ap.add_argument("--apply", action="store_true", help="delete; without it only count")
    args = ap.parse_args(argv)

    originals = load_originals(args.db)
    webview = args.upload_dir / "webview"
    media = args.upload_dir / "media"
    stats = {"variants": 0, "unknown_object": 0, "unknown_size": 0, "ok": 0, "enlarged": 0, "deleted": 0}
    for tenant_dir in sorted(p for p in webview.iterdir() if p.is_dir()):
        tenant = tenant_dir.name
        for f in tenant_dir.iterdir():
            m = NAME.match(f.name)
            if not m or not f.is_file():
                continue
            stats["variants"] += 1
            orig = originals.get((tenant, m.group("stem")))
            if orig is None:
                stats["unknown_object"] += 1
                continue
            key, w, h = orig
            if not (w and h):
                size = header_size(media / tenant / key)
                if size is None:
                    stats["unknown_size"] += 1
                    continue
                w, h = size
            var = header_size(f)
            if var is None:
                stats["unknown_size"] += 1
                continue
            if max(var) <= max(w, h):
                stats["ok"] += 1
                continue
            stats["enlarged"] += 1
            if args.apply:
                f.unlink(missing_ok=True)
                stats["deleted"] += 1
    print(" ".join(f"{k}={v}" for k, v in stats.items()), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
