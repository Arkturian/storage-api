"""#7000: queue the stream for videos that have none, e.g. on an instance that
had no transcoding until now.

Run in the code folder of storage-api, as its user and with its .env:
    python scripts/hls_nachholen.py [--mandant <tenant>] [--auch-fehlgeschlagen]
                                    [--haengend-stunden <n>] [--apply]
Without --apply it only counts. --haengend-stunden (by hand only, at least 2,
above the task's one-hour limit) also takes videos still "queued" or
"processing" whose row has not changed for that many hours: an attempt whose
task was lost, e.g. a worker that gave up before #7000 noted why. Encrypted and external objects are never
queued; a reference only with its file checked again against its roots and
its Drive view, as at registration.
"""
import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import database  # noqa: E402  (looked up per run, not bound at import)
from models import StorageObject  # noqa: E402
from storage.transcoding_helper import NICHT_EINGERICHTET, TranscodingHelper, enqueue_transcoding  # noqa: E402


MIN_HAENGEND_STUNDEN = 2


def kandidaten(db, mandant=None, auch_fehlgeschlagen=False, haengend_stunden=None):
    # Without a stream and never queued (or failed), or an attempt the queue
    # refused, also for a video whose older stream shows old bytes (#7000 M1).
    ohne_stream = StorageObject.hls_url.is_(None) & (
        StorageObject.transcoding_status.is_(None)
        | StorageObject.transcoding_status.in_(["failed"] if auch_fehlgeschlagen else []))
    q = (db.query(StorageObject)
         .filter(StorageObject.mime_type.like("video/%"),
                 StorageObject.tombstoned_at.is_(None), StorageObject.encrypted.is_(False),
                 StorageObject.storage_mode.in_(("copy", "reference")))
         .filter(ohne_stream | (StorageObject.transcoding_status == NICHT_EINGERICHTET)
                 | _haengend(haengend_stunden)))
    if mandant:
        q = q.filter(StorageObject.tenant_id == mandant)
    return q.order_by(StorageObject.id).all()


def _haengend(stunden):
    """Still "queued"/"processing", the row unchanged for `stunden` hours."""
    if not stunden:
        return StorageObject.id.is_(None)  # matches nothing
    grenze = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=stunden)
    return (StorageObject.transcoding_status.in_(("queued", "processing"))
            & (StorageObject.updated_at < grenze))


def _stunden(wert):
    n = int(wert)
    if n < MIN_HAENGEND_STUNDEN:
        raise argparse.ArgumentTypeError(f"at least {MIN_HAENGEND_STUNDEN} (the task may run one hour)")
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mandant")
    ap.add_argument("--auch-fehlgeschlagen", action="store_true")
    ap.add_argument("--haengend-stunden", type=_stunden)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    grund = TranscodingHelper.grund_aus()
    db = database.SessionLocal()
    try:
        objekte = kandidaten(db, a.mandant, a.auch_fehlgeschlagen, a.haengend_stunden)
        print(f"{len(objekte)} videos without a stream" + ("" if a.apply else " (count only, --apply queues)"))
        if not a.apply:
            return 0
        if grund:
            print(f"refused: {grund}")
            return 2
        from storage import references
        eingereiht = uebersprungen = 0
        for obj in objekte:
            quelle = None
            if obj.storage_mode == "reference":
                quelle = references.path_at_read(obj)
                if quelle is None:
                    print(f"  {obj.id}: reference not readable inside its roots, skipped")
                    uebersprungen += 1
                    continue
            if enqueue_transcoding(obj.id, quelle):
                eingereiht += 1
            else:
                uebersprungen += 1
        print(f"queued {eingereiht}, skipped {uebersprungen}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
