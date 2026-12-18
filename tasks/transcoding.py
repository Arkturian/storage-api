"""
Celery tasks for video transcoding
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
from celery import Task
from .base import BaseStorageTask

# #7000: loaded with the worker, while its code folder is on sys.path for
# certain. The final failure below must be able to say so on the object even
# when a module the task loads later is missing (cerne, 17.12.2026:
# "No module named 'models'" in a unit without PYTHONPATH).
import database
import models

logger = logging.getLogger(__name__)

# The same value as storage.transcoding_helper.NICHT_EINGERICHTET (the test
# holds them together); that module is not loaded here with the worker.
NICHT_EINGERICHTET = "nicht_eingerichtet"


class TranscodingTask(BaseStorageTask):
    """Base class for transcoding tasks with DB session management"""
    pass


def _reference_source_problem(source_path: Optional[str]) -> Optional[str]:
    """Why a reference's handed-over source may not be read, or None.

    Checked again here because time passes between enqueue and the run: the
    path must still be absolute, free of symlinks (resolves to itself) and a
    regular file."""
    if not source_path:
        return "reference without a checked source path"
    p = Path(source_path)
    if not p.is_absolute():
        return "reference source path is not absolute"
    try:
        if p.resolve(strict=True) != p:
            return "reference source path is a symlink now"
        if not p.is_file():
            return "reference source is not a regular file"
    except (OSError, RuntimeError):
        return "reference source file is missing"
    return None


def _vermerken_gescheitert(storage_object_id: int, exc: BaseException) -> None:
    """#7000: the task gave up after its retries. If the object still shows a
    pending attempt ("queued" or "processing"), it says why instead of staying
    "queued" for good. A missing module is a fault in how the worker is set
    up: "nicht_eingerichtet", which the backlog run (scripts/hls_nachholen.py)
    queues again once the worker is repaired. Anything else is "failed" and is
    not retried on its own, so a broken video does not occupy ffmpeg every
    hour. A finished or newer state is left alone."""
    aufbau = isinstance(exc, ImportError)
    stand = NICHT_EINGERICHTET if aufbau else "failed"
    grund = (f"transcoding worker {'is not set up' if aufbau else 'gave up'}: "
             f"{type(exc).__name__}: {exc}")[:500]
    db = database.SessionLocal()
    try:
        obj = db.get(models.StorageObject, storage_object_id)
        if obj is not None and obj.transcoding_status in ("queued", "processing"):
            obj.transcoding_status, obj.transcoding_error = stand, grund
            db.commit()
    finally:
        db.close()


def _process_video_transcoding_impl(storage_object_id: int, source_path: Optional[str] = None) -> dict:
    """
    Process video transcoding for a storage object

    This is the actual task function that will be called by Celery.
    Uses the transcoding helper which handles both local and remote transcoding.

    Args:
        storage_object_id: ID of the storage object to transcode

    Returns:
        dict: Result with success status and message
    """
    from database import SessionLocal
    from models import StorageObject
    from storage.transcoding_helper import TranscodingHelper
    from config import settings

    logger.info(f"🎬 Starting video transcoding for storage object {storage_object_id}")

    db = SessionLocal()
    try:
        # Get storage object
        storage_obj = db.get(StorageObject, storage_object_id)
        if not storage_obj:
            logger.error(f"❌ Storage object {storage_object_id} not found")
            return {"success": False, "error": "Storage object not found"}

        # Check if it's a video
        if not storage_obj.mime_type or not storage_obj.mime_type.startswith("video/"):
            logger.warning(f"⚠️ Storage object {storage_object_id} is not a video (mime: {storage_obj.mime_type})")
            return {"success": False, "error": "Not a video file"}

        # #6934 M1: replaced without a stream after this task was queued.
        from storage.transcoding_helper import OHNE_STREAM
        if storage_obj.transcoding_status == OHNE_STREAM:
            logger.info(f"storage object {storage_object_id} was replaced without a stream: not transcoded")
            return {"success": False, "error": "replaced without a stream (hls=false)"}

        # Update status to processing
        storage_obj.transcoding_status = "processing"
        storage_obj.transcoding_progress = 0
        storage_obj.transcoding_error = None
        # #7000 H1 (Cloud-worker2): every attempt marks its start. A redelivered
        # or retried attempt finds the row already "processing"/0, so without
        # this nothing changes and updated_at keeps the first attempt's time;
        # hls_nachholen --haengend-stunden would then queue a running video twice.
        storage_obj.updated_at = datetime.utcnow()
        db.commit()

        # Get file path
        # Construct path based on storage mode
        if storage_obj.storage_mode == "reference":
            # Projekt 67 / I7: storage-api checked the reference against its
            # roots (references.path_at_read) and passed the real file. The
            # worker has no reference roots and never reads reference_path on
            # its own: without a checked path there is nothing to transcode.
            problem = _reference_source_problem(source_path)
            if problem:
                logger.error(f"❌ Reference {storage_object_id} not transcoded: {problem}")
                storage_obj.transcoding_status = "failed"
                storage_obj.transcoding_error = problem
                db.commit()
                return {"success": False, "error": problem}
            source_path = Path(source_path)
        elif storage_obj.storage_mode == "external":
            logger.error(f"❌ Cannot transcode external storage object {storage_object_id}")
            storage_obj.transcoding_status = "failed"
            storage_obj.transcoding_error = "Cannot transcode external storage"
            db.commit()
            return {"success": False, "error": "Cannot transcode external storage"}
        else:
            # Standard copy mode - file is in uploads directory
            # The authoritative tenant is the COLUMN — metadata_json["tenant_id"]
            # is only written when the upload came through a tenant API key, so
            # relying on it silently sent every other tenant's videos to the
            # "arkturian" directory and failed with "Source file not found"
            # (verified on object 116760, tenant=arkserver, 2026-08-01).
            tenant_id = (
                getattr(storage_obj, "tenant_id", None)
                or (storage_obj.metadata_json or {}).get("tenant_id")
                or "arkturian"
            )
            uploads_dir = Path(settings.STORAGE_UPLOAD_DIR)
            source_path = uploads_dir / "media" / tenant_id / storage_obj.object_key

        if not source_path.exists():
            logger.error(f"❌ Source file not found: {source_path}")
            storage_obj.transcoding_status = "failed"
            storage_obj.transcoding_error = f"Source file not found: {source_path}"
            db.commit()
            return {"success": False, "error": f"Source file not found: {source_path}"}

        # Output goes to: uploads/media/{tenant}/{object_key_without_ext}_transcoded/,
        # for references too — never next to the original (Projekt 67 / I7).
        from storage.transcoding_helper import hls_output_dir
        output_dir = hls_output_dir(storage_obj)
        output_dir.mkdir(parents=True, exist_ok=True)

        logger.info(f"📂 Source: {source_path}")
        logger.info(f"📂 Output: {output_dir}")
        logger.info(f"🔧 Mode: {settings.TRANSCODING_MODE}")
        logger.info(f"📦 Response Mode: {settings.TRANSCODING_RESPONSE_MODE}")

        # Transcode using helper (handles both local and remote)
        success = TranscodingHelper.transcode_video_sync(
            source_path=source_path,
            output_dir=output_dir,
            storage_object_id=storage_object_id
        )

        if success:
            logger.info(f"✅ Transcoding completed for storage object {storage_object_id}")
            return {"success": True, "message": "Transcoding completed"}
        else:
            logger.error(f"❌ Transcoding failed for storage object {storage_object_id}")
            return {"success": False, "error": "Transcoding failed"}

    except Exception as e:
        logger.error(f"❌ Transcoding error for storage object {storage_object_id}: {e}")
        import traceback
        traceback.print_exc()

        # Update DB with error
        try:
            storage_obj = db.get(StorageObject, storage_object_id)
            if storage_obj:
                storage_obj.transcoding_status = "failed"
                # #7000: Celery's soft limit raises with an empty text; say what happened.
                storage_obj.transcoding_error = (
                    "transcoding stopped at the worker's time limit (55 min)"
                    if type(e).__name__ == "SoftTimeLimitExceeded" else str(e))
                db.commit()
        except Exception as db_error:
            logger.error(f"Failed to update DB with error: {db_error}")

        return {"success": False, "error": str(e)}
    finally:
        db.close()

# Create Celery task
from celery_app import app

@app.task(
    name='tasks.transcoding.process_video_transcoding',
    base=TranscodingTask,
    bind=True,
    max_retries=2,
    default_retry_delay=60,  # 1 minute
    time_limit=3600,  # 1 hour hard limit
    soft_time_limit=3300,  # 55 minutes soft limit
)
def process_video_transcoding(self, storage_object_id: int, source_path: Optional[str] = None) -> dict:
    """
    Celery task for video transcoding

    Args:
        storage_object_id: ID of the storage object to transcode

    Returns:
        dict: Result with success status
    """
    try:
        return _process_video_transcoding_impl(storage_object_id, source_path)
    except Exception as exc:
        logger.error(f"Transcoding task failed for object {storage_object_id}: {exc}")
        if self.request.retries >= self.max_retries:
            # #7000: no retry left; the object says why (see _vermerken_gescheitert)
            try:
                _vermerken_gescheitert(storage_object_id, exc)
            except Exception as db_error:
                logger.error(f"Could not note the failure on object {storage_object_id}: {db_error}")
            raise
        raise self.retry(exc=exc)
