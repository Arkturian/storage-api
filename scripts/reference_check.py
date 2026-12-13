#!/usr/bin/env python3
"""Check every path reference against its file (#4561).

For each reference object (absolute reference_path) it compares
the file with the stored baseline, like a read through /storage/media would:

* changed   — new bytes: checksum updated, derivatives dropped, reference_changed_at set,
              a video is transcoded again from the checked file
* missing   — the file is gone: reference_state="missing" (the object stays)
* moved     — renamed or moved inside its Drive view: the object follows (#6443)
* restored  — a missing file is back: reference_state="ok"
* skipped   — its root is absent or empty (an unmounted share looks like a
              deleted folder), or it lies under no allowed root
* unreadable — EACCES on the file: an error of this run, no state change

Output: one JSON object per line for every object that is not plainly "ok",
then one summary line {"summary": {...}}. Exit 0 = run complete, 1 = error.
Never deletes anything and never prints file contents.

Run with the service's environment (DATABASE_URL, STORAGE_REFERENCE_*), from
the deployed directory and its venv, as the service user:
    set -a; . <env-file>; set +a; venv/bin/python scripts/reference_check.py [--tenant T] [--limit N]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

with contextlib.redirect_stdout(sys.stderr):
    from database import SessionLocal  # noqa: E402
    from models import StorageObject  # noqa: E402
    from storage import drive_kennung, references  # noqa: E402


def run(db, *, tenant=None, limit=None, out=sys.stdout) -> dict:
    q = db.query(StorageObject).filter(StorageObject.storage_mode == "reference",
                                       StorageObject.reference_path.like("/%"))
    if tenant:
        q = q.filter(StorageObject.tenant_id == tenant)
    q = q.order_by(StorageObject.id)
    if limit:
        q = q.limit(limit)
    summary = {"checked": 0, "ok": 0, "changed": 0, "missing": 0, "restored": 0, "moved": 0,
               "skipped": 0, "unreadable": 0, "refused": 0}
    present: dict = {}
    confirmed: set = set()
    for obj in q.yield_per(200):
        summary["checked"] += 1
        root = references.root_of(obj)
        if root is None:
            status = "skipped"
            reason = "no allowed root"
        else:
            if root not in present:
                present[root] = references.root_present(root)
            if not present[root]:
                status, reason = "skipped", "root absent or empty"
            else:
                reason = None
                res = references.check(obj, db, resolve=references.path_at_read)
                if res.missing:
                    # Read the view once more before believing it: a file may
                    # have moved between folders while the first walk ran.
                    if obj.opencloud_file_id and root not in confirmed:
                        drive_kennung.suche.vergessen(root)
                        confirmed.add(root)
                    res = references.check(obj, db, resolve=references.path_at_read, mark_missing=True)
                references.renew_hls_if_changed(obj, res)  # Projekt 67 / I7
                status = ("unreadable" if res.unreadable else "skipped" if res.root_unavailable else
                          "missing" if res.missing else
                          "refused" if res.refused else "restored" if res.restored else
                          "changed" if res.changed else "moved" if res.moved else "ok")
        summary[status] += 1
        if status != "ok":
            line = {"id": obj.id, "tenant": obj.tenant_id, "status": status}
            if reason:
                line["reason"] = reason
            print(json.dumps(line), file=out)
    print(json.dumps({"summary": summary}), file=out)
    return summary


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tenant")
    p.add_argument("--limit", type=int)
    a = p.parse_args(argv)
    db = SessionLocal()
    try:
        run(db, tenant=a.tenant, limit=a.limit)
    except Exception as exc:  # reported, never swallowed: exit 1 with the reason
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}), file=sys.stdout)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
