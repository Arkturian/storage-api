"""
Transcoding helper for storage API

Integrates the transcoding package with storage uploads
"""

import asyncio
from pathlib import Path
from typing import Optional
from config import settings
import logging

# Import our transcoding package
try:
    from transcoding import TranscoderFactory, TranscodingConfig, TranscodingMode
    TRANSCODING_AVAILABLE = True
except ImportError:
    TRANSCODING_AVAILABLE = False
    logging.warning("Transcoding package not available")


def _tenant_of(storage_obj) -> str:
    return (getattr(storage_obj, "tenant_id", None)
            or (getattr(storage_obj, "metadata_json", None) or {}).get("tenant_id")
            or "arkturian")


def _base_key(storage_obj) -> str:
    return storage_obj.object_key.rsplit(".", 1)[0]


def hls_dir_name(storage_obj) -> str:
    return f"{_base_key(storage_obj)}_transcoded"


def hls_output_dir(storage_obj) -> Path:
    """Where the HLS of an object lives: always in storage's own upload tree,
    for copies and references alike (Projekt 67 / I7). The same tenant and
    stem as hls_url_for(), so nginx and hls_zugang find it. Before, a
    reference's HLS went next to the original (a foreign, read-only folder)."""
    return Path(settings.STORAGE_UPLOAD_DIR) / "media" / _tenant_of(storage_obj) / hls_dir_name(storage_obj)


def hls_url_for(storage_obj) -> str:
    return f"{settings.VOD_BASE_URL}/media/{_tenant_of(storage_obj)}/{hls_dir_name(storage_obj)}/master.m3u8"


def has_or_gets_stream(storage_obj) -> bool:
    """Is there an HLS stream for this object, or is one being built?

    The database names streams since the transcoding queue; older ones are only
    known by their folder, beside the file under its own stem."""
    if storage_obj.hls_url or storage_obj.transcoding_status in ("queued", "processing"):
        return True
    media = Path(settings.STORAGE_UPLOAD_DIR) / "media" / _tenant_of(storage_obj)
    return any((media / name / "master.m3u8").is_file()
               for name in (hls_dir_name(storage_obj), _base_key(storage_obj)))


TRANSCODING_TASK = "tasks.transcoding.process_video_transcoding"   # as registered in tasks/transcoding.py


NICHT_EINGERICHTET = "nicht_eingerichtet"
# #6934 M1 (ReviewCodex 37090): replaced with hls=false. The choice stays on the
# object; enqueue_transcoding refuses it on every path until a replace without
# hls=false lifts it.
OHNE_STREAM = "ohne_stream"


def _vermerken(storage_object_id: int, auftrag: str, grund: str) -> None:
    """#7000: this queuing attempt failed; the object says why, whether or not
    an older stream exists. Only if the object still shows exactly this attempt
    (still "queued", same stamp): a later attempt, a running or a finished job
    is left alone."""
    from database import SessionLocal
    from models import StorageObject
    db_session = SessionLocal()
    try:
        obj = db_session.get(StorageObject, storage_object_id)
        if (obj is not None and obj.transcoding_status == "queued"
                and (obj.metadata_json or {}).get("transcoding_queued_at") == auftrag):
            obj.transcoding_status = NICHT_EINGERICHTET
            obj.transcoding_error = grund
            db_session.commit()
    finally:
        db_session.close()


def enqueue_transcoding(storage_object_id: int, source_path: Optional[Path] = None) -> bool:
    """Mark the object queued and hand it to the transcoding queue. False if
    transcoding is off. `source_path` is the CHECKED file of a reference
    (references.path_at_read in storage-api): the worker does not carry the
    reference roots, so it must not resolve reference_path itself.

    The task is sent by name. Importing the `tasks` package here would load
    the AI tasks and open the vector database, which a sync run outside the
    service has no business with and may not write (#6443, 13.12.2026). If the
    queue refuses the task, the object says so (nicht_eingerichtet, #7000) and
    the error goes to the caller: "queued" always means it is in the queue.
    Without transcoding on this instance the object says that, too."""
    from datetime import datetime, timezone
    from database import SessionLocal
    from models import StorageObject

    db_session = SessionLocal()
    try:
        obj = db_session.get(StorageObject, storage_object_id)
        if obj is None or not (obj.mime_type or "").lower().startswith("video/"):
            return False
        # #6934 M1: a replace with hls=false may commit between this read and
        # the write below. Each write is therefore one conditional UPDATE that
        # checks the choice again (ReviewCodex #7000/37217), never a plain
        # assignment over a row read earlier.
        frei = (StorageObject.id == storage_object_id) & (
            StorageObject.transcoding_status.is_(None) | (StorageObject.transcoding_status != OHNE_STREAM))
        if not TranscodingHelper.is_enabled():
            db_session.query(StorageObject).filter(frei).update(
                {StorageObject.transcoding_status: NICHT_EINGERICHTET,
                 StorageObject.transcoding_error: TranscodingHelper.grund_aus() or "transcoding is not set up on this instance"},
                synchronize_session=False)
            db_session.commit()
            return False
        md = dict(obj.metadata_json or {})
        auftrag = datetime.now(timezone.utc).isoformat()
        md["transcoding_queued_at"] = auftrag
        gesetzt = db_session.query(StorageObject).filter(frei).update(
            {StorageObject.transcoding_status: "queued", StorageObject.metadata_json: md},
            synchronize_session=False)
        db_session.commit()
        if not gesetzt:
            logging.getLogger(__name__).info("storage object %s was replaced without a stream (hls=false): not queued", storage_object_id)
            return False
    finally:
        db_session.close()
    kwargs = {} if source_path is None else {"source_path": str(source_path)}
    try:
        from celery_app import app
        app.send_task(TRANSCODING_TASK, args=(storage_object_id,), kwargs=kwargs)
    except Exception as exc:
        # #7000: the upload stays; the object says why it has no stream. Sync
        # runs queue objects in this state again, as before with no status.
        _vermerken(storage_object_id, auftrag, f"transcoding queue not reachable: {type(exc).__name__}")
        raise
    return True


def _lokal_umwandeln(source_path: Path, output_dir: Path, storage_object_id: int) -> bool:
    """The "lokal" mode (#7000): HLS from ffmpeg in this worker, result on the object."""
    from database import SessionLocal
    from models import StorageObject
    from storage import hls_lokal
    fehler = None
    try:
        stufen = hls_lokal.umwandeln(source_path, output_dir, settings.TRANSCODING_MAX_SEKUNDEN)
    except hls_lokal.HlsFehler as exc:
        fehler = str(exc)
    db_session = SessionLocal()
    try:
        obj = db_session.get(StorageObject, storage_object_id)
        if obj is None:
            logging.error(f"Storage object {storage_object_id} not found after transcoding")
            return False
        if fehler:
            logging.error(f"❌ HLS for storage object {storage_object_id} failed: {fehler}")
            obj.transcoding_status, obj.transcoding_error = "failed", fehler
        else:
            logging.info(f"✅ HLS for storage object {storage_object_id}: {', '.join(stufen)}")
            obj.transcoding_status, obj.transcoding_progress, obj.transcoding_error = "completed", 100, None
            obj.hls_url = hls_url_for(obj)
        db_session.commit()
        return fehler is None
    finally:
        db_session.close()


class TranscodingHelper:
    """Helper class for video transcoding integration"""

    @staticmethod
    def ist_lokal() -> bool:
        """#7000: HLS with ffmpeg in the worker itself (storage/hls_lokal.py)."""
        return (settings.TRANSCODING_MODE or "").strip().lower() == "lokal"

    @staticmethod
    def grund_aus() -> Optional[str]:
        """Why no video is transcoded on this instance, or None when it is."""
        mode = (settings.TRANSCODING_MODE or "").strip().lower()
        if mode in ("", "disabled"):
            return "transcoding is switched off on this instance (TRANSCODING_MODE)"
        if mode == "lokal":
            from storage import hls_lokal
            fehlt = hls_lokal.werkzeuge_fehlen()
            return f"transcoding is not set up on this instance: {fehlt}" if fehlt else None
        if not TRANSCODING_AVAILABLE:
            return "transcoding is not set up on this instance (no transcoder package)"
        return None

    @staticmethod
    def is_enabled() -> bool:
        """Check if transcoding is enabled"""
        return TranscodingHelper.grund_aus() is None

    @staticmethod
    def should_transcode(mime_type: Optional[str]) -> bool:
        """Check if this file should be transcoded"""
        if not TranscodingHelper.is_enabled():
            return False

        if not mime_type:
            return False

        return mime_type.startswith("video/")

    @staticmethod
    async def transcode_video(
        source_path: Path,
        output_dir: Path,
        storage_object_id: int
    ) -> bool:
        """
        Transcode a video file

        Args:
            source_path: Path to source video
            output_dir: Directory for transcoded files
            storage_object_id: Storage object ID for reference

        Returns:
            bool: True if transcoding was started/succeeded
        """
        if TranscodingHelper.ist_lokal():
            # Same thread as the caller, never a helper thread: a time limit
            # raised in the task must stop the run (#7000, review M2).
            return _lokal_umwandeln(source_path, output_dir, storage_object_id)
        if not TRANSCODING_AVAILABLE:
            logging.error("Transcoding requested but package not available")
            return False

        try:
            # Create transcoding config
            config = TranscodingConfig.from_env(
                mode_str=settings.TRANSCODING_MODE,
                remote_url=settings.TRANSCODING_API_URL,
                remote_key=settings.TRANSCODING_API_KEY,
                remote_response_mode=settings.TRANSCODING_RESPONSE_MODE
            )

            # Create transcoder
            transcoder = TranscoderFactory.create(config)

            # Check availability
            if not await transcoder.check_availability():
                logging.error(f"Transcoder not available (mode: {settings.TRANSCODING_MODE})")
                return False

            logging.info(f"🎬 Starting transcoding for storage object {storage_object_id}")
            logging.info(f"   Mode: {settings.TRANSCODING_MODE}")
            logging.info(f"   Source: {source_path}")
            logging.info(f"   Output: {output_dir}")

            # Create output directory
            output_dir.mkdir(parents=True, exist_ok=True)

            # Transcode (this will run async)
            import time as _time
            job_started = _time.time()
            result = await transcoder.transcode(source_path, output_dir)

            # A re-transcode with a different ladder (4k/1080p/720p replacing
            # 1080p/720p/480p on 2026-09-10) left the previous rendition's
            # playlist and 24 segments as orphans next to the new master.
            # Remove playlists/segments older than this job — only on success,
            # so a failed run keeps the old set playable. Done here, in front
            # of both response modes, because this is the path the worker
            # actually takes (the transcoding package handles the transfer).
            if result.success:
                for stale in list(output_dir.glob("*.m3u8")) + list(output_dir.glob("*.ts")):
                    try:
                        if stale.stat().st_mtime < job_started - 1:
                            stale.unlink()
                    except OSError as unlink_err:
                        logging.warning(f"⚠️ Could not remove stale {stale.name}: {unlink_err}")

            # Update database with transcoding result
            from database import SessionLocal
            from models import StorageObject
            import shutil

            db_session = SessionLocal()
            try:
                storage_obj = db_session.get(StorageObject, storage_object_id)
                if storage_obj:
                    if result.success:
                        # Handle response based on mode
                        response_mode = result.metadata.get("response_mode", "zip")
                        variant_count = 0

                        if response_mode == "path":
                            # Path mode: Files are in temp directory on same server, copy them
                            source_output_dir = Path(result.metadata.get("output_dir", ""))
                            variants_data = result.metadata.get("variants", [])
                            variant_count = len(variants_data)

                            if source_output_dir and source_output_dir.exists():
                                logging.info(f"📁 Copying HLS files from {source_output_dir} to {output_dir}")

                                # Copy all files from source to destination
                                for item in source_output_dir.iterdir():
                                    dest_path = output_dir / item.name
                                    if item.is_file():
                                        shutil.copy2(item, dest_path)
                                        logging.info(f"   Copied: {item.name}")

                                # Cleanup temp directory
                                try:
                                    shutil.rmtree(source_output_dir.parent)
                                    logging.info(f"🧹 Cleaned up temp directory")
                                except Exception as cleanup_err:
                                    logging.warning(f"⚠️ Failed to cleanup temp dir: {cleanup_err}")

                            logging.info(f"✅ Transcoding completed for storage object {storage_object_id}")
                            logging.info(f"   Created {variant_count} variants (path mode)")
                            for v in variants_data:
                                logging.info(f"      - {v.get('name')}: {v.get('resolution')} @ {v.get('bitrate_mbps', 0):.1f} Mbps")
                        else:
                            # ZIP mode: Files already extracted to output_dir
                            variant_count = len(result.variants)
                            logging.info(f"✅ Transcoding completed for storage object {storage_object_id}")
                            logging.info(f"   Created {variant_count} variants (zip mode)")
                            for variant in result.variants:
                                logging.info(f"      - {variant.name}: {variant.resolution} @ {variant.bitrate_mbps:.1f} Mbps")

                        if result.thumbnails:
                            logging.info(f"   Generated {len(result.thumbnails)} thumbnails")

                        # Update database status
                        storage_obj.transcoding_status = "completed"
                        storage_obj.transcoding_progress = 100
                        storage_obj.transcoding_error = None

                        # Set HLS URL (master.m3u8 in output directory)
                        hls_master = output_dir / "master.m3u8"
                        if hls_master.exists():
                            # Construct public URL for HLS master playlist using VOD_BASE_URL
                            storage_obj.hls_url = hls_url_for(storage_obj)
                            logging.info(f"   HLS URL set to: {storage_obj.hls_url}")

                        db_session.commit()
                        logging.info(f"   Database updated - status: completed")
                        return True
                    else:
                        logging.error(f"❌ Transcoding failed for storage object {storage_object_id}: {result.error}")

                        # Update database with failure
                        storage_obj.transcoding_status = "failed"
                        storage_obj.transcoding_error = str(result.error)
                        db_session.commit()
                        logging.info(f"   Database updated - status: failed")
                        return False
                else:
                    logging.error(f"Storage object {storage_object_id} not found in database")
                    return False
            finally:
                db_session.close()

        except Exception as e:
            logging.error(f"❌ Transcoding error for storage object {storage_object_id}: {e}")
            import traceback
            traceback.print_exc()
            return False

    @staticmethod
    async def start_background_transcoding(
        source_path: Path,
        output_dir: Path,
        storage_object_id: int
    ):
        """
        Start transcoding - simplified synchronous ZIP mode

        Sends file to transcoding-api, receives ZIP with HLS files, extracts and updates DB.

        Args:
            source_path: Path to source video
            output_dir: Directory for transcoded files (will be created)
            storage_object_id: Storage object ID for reference
        """
        import httpx
        import zipfile
        import shutil

        try:
            logging.info(f"🎬 Starting transcoding for storage object {storage_object_id}")
            logging.info(f"   Source: {source_path}")
            logging.info(f"   Output: {output_dir}")

            # Check if transcoding is enabled
            if not TRANSCODING_AVAILABLE:
                logging.error("❌ Transcoding package not available")
                return

            if settings.TRANSCODING_MODE.lower() == "disabled":
                logging.error("❌ Transcoding is disabled")
                return

            # Upload to transcoding-api and receive ZIP. The call is synchronous
            # on the wire: the response starts only when EVERY tier is encoded.
            # 600 s was enough for the fixed 1080p ladder (~7.5 min on 4K
            # masters) but not for a 4K top tier — the client would give up
            # while ffmpeg keeps running and the result is never fetched.
            # Aligned with the Celery soft limit (3300 s) instead.
            async with httpx.AsyncClient(timeout=httpx.Timeout(3300.0, connect=30.0)) as client:
                with open(source_path, "rb") as f:
                    files = {"file": (source_path.name, f, "video/mp4")}

                    logging.info(f"📤 Uploading to {settings.TRANSCODING_API_URL}/transcode-sync...")

                    response = await client.post(
                        f"{settings.TRANSCODING_API_URL}/transcode-sync",
                        files=files
                    )

                    if response.status_code == 200:
                        # Received ZIP file - extract it
                        output_dir.mkdir(parents=True, exist_ok=True)

                        zip_path = output_dir.parent / f"temp_{storage_object_id}.zip"
                        with open(zip_path, "wb") as zf:
                            zf.write(response.content)

                        logging.info(f"📦 Received ZIP: {len(response.content)} bytes")

                        # Drop the previous rendition first — a re-transcode
                        # with a different ladder (e.g. 4k/1080p/720p replacing
                        # 1080p/720p/480p) would otherwise leave orphan
                        # playlists and segments next to the new master.
                        # Only on success: a failed run keeps the old HLS set.
                        for stale in list(output_dir.glob("*.m3u8")) + list(output_dir.glob("*.ts")):
                            try:
                                stale.unlink()
                            except OSError as unlink_err:
                                logging.warning(f"⚠️ Could not remove stale {stale.name}: {unlink_err}")
                        # Extract ZIP
                        with zipfile.ZipFile(zip_path, 'r') as zipf:
                            zipf.extractall(output_dir)

                        zip_path.unlink()  # Remove temp ZIP

                        files_created = list(output_dir.glob("*"))
                        logging.info(f"✅ Extracted {len(files_created)} files to {output_dir}")

                        # Update database
                        from database import SessionLocal
                        from models import StorageObject

                        db_session = SessionLocal()
                        try:
                            storage_obj = db_session.get(StorageObject, storage_object_id)
                            if storage_obj:
                                storage_obj.transcoding_status = "completed"
                                storage_obj.transcoding_progress = 100
                                storage_obj.transcoding_error = None

                                # Set HLS URL
                                storage_obj.hls_url = hls_url_for(storage_obj)

                                db_session.commit()
                                logging.info(f"✅ Transcoding completed!")
                                logging.info(f"   HLS URL: {storage_obj.hls_url}")
                        finally:
                            db_session.close()

                    else:
                        logging.error(f"❌ Transcoding failed: {response.status_code}")

                        # Update DB with failure
                        from database import SessionLocal
                        from models import StorageObject

                        db_session = SessionLocal()
                        try:
                            storage_obj = db_session.get(StorageObject, storage_object_id)
                            if storage_obj:
                                storage_obj.transcoding_status = "failed"
                                storage_obj.transcoding_error = f"API error: {response.status_code}"
                                db_session.commit()
                        finally:
                            db_session.close()

        except Exception as e:
            logging.error(f"❌ Transcoding error: {e}")
            # Without this the object stayed 'processing' forever after a
            # client-side timeout or network error.
            try:
                from database import SessionLocal
                from models import StorageObject
                db_session = SessionLocal()
                try:
                    storage_obj = db_session.get(StorageObject, storage_object_id)
                    if storage_obj:
                        storage_obj.transcoding_status = "failed"
                        storage_obj.transcoding_error = f"{type(e).__name__}: {e}"[:500]
                        db_session.commit()
                finally:
                    db_session.close()
            except Exception as db_err:
                logging.error(f"Failed to record transcoding failure: {db_err}")
            import traceback
            traceback.print_exc()

    @staticmethod
    def transcode_video_sync(source_path: Path, output_dir: Path, storage_object_id: int) -> bool:
        """
        Synchronous wrapper for transcode_video (for use in Celery tasks)

        Args:
            source_path: Path to source video
            output_dir: Directory for transcoded files
            storage_object_id: Storage object ID

        Returns:
            bool: True if transcoding succeeded
        """
        if TranscodingHelper.ist_lokal():
            # #7000: directly in the task's thread. Celery's soft time limit is
            # raised here; subprocess.run then kills ffmpeg and hls_lokal leaves
            # the target as it was. No thread can finish later and write
            # "completed" after the task reported "failed".
            return _lokal_umwandeln(source_path, output_dir, storage_object_id)

        import asyncio

        # Run async function in event loop
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(
                TranscodingHelper.transcode_video(source_path, output_dir, storage_object_id)
            )
            return result
        finally:
            loop.close()


# Convenience function for easy import
async def transcode_if_needed(
    source_path: Path,
    mime_type: Optional[str],
    storage_object_id: int,
    output_dir: Optional[Path] = None
) -> bool:
    """
    Transcode video if needed

    Args:
        source_path: Path to uploaded file
        mime_type: MIME type of file
        storage_object_id: Storage object ID
        output_dir: Optional output directory (defaults to source_path parent / basename)

    Returns:
        bool: True if transcoding was triggered
    """
    if not TranscodingHelper.should_transcode(mime_type):
        return False

    if output_dir is None:
        # Default: create directory next to source file
        basename = source_path.stem
        output_dir = source_path.parent / basename

    # Start transcoding in background
    await TranscodingHelper.start_background_transcoding(
        source_path,
        output_dir,
        storage_object_id
    )

    return True
