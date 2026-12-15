from __future__ import annotations

import asyncio

from storage import origin_tenant as _origin_tenant
from typing import Optional
from sqlalchemy.orm import Session

from models import StorageObject
from storage.service import generic_storage


async def save_file_and_record(
    db: Session,
    *,
    owner_user_id: int,
    data: bytes,
    original_filename: str,
    context: Optional[str] = None,
    is_public: bool = False,
    collection_id: Optional[str] = None,
    link_id: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    storage_mode: str = "copy",
    reference_path: Optional[str] = None,
    external_uri: Optional[str] = None,
    ai_context_metadata: Optional[dict] = None,
    tenant_id: Optional[str] = None,
    mime_type: Optional[str] = None,
    ttl_hours: Optional[int] = None,
    encrypted: bool = False,
    streamed: Optional[dict] = None,
) -> StorageObject:
    """Save file via GenericStorageService and create a StorageObject row.

    streamed (#4329): {src_path, size, checksum, head} of a body already on
    disk in generic_storage.stream_dir(tenant); `data` is then ignored.
    With encrypted=True it is {src_path, seal, plain_size, checksum, head}:
    ciphertext already in generic_storage.encrypted_spool_path() (6701/N1).

    encrypted=True (#3230): copy mode only; ciphertext on disk, wrapped keys in
    the row, always private (is_public=0 + private_media=1, one-way), no
    title taken from the file, no embedded metadata.

    Args:
        storage_mode: "copy" (default) saves file to storage, "reference" for filesystem path, "external" for web URI
        reference_path: Required when storage_mode="reference" - path to existing file (e.g., "/mnt/oneal/2026/Helmets/Airframe.jpg")
        external_uri: Required when storage_mode="external" - external web URI (file remains on external server)
        ai_context_metadata: Optional context for AI analysis (file_path, brand, year, category, etc.)

    Returns the persisted StorageObject.
    """
    if encrypted:
        if storage_mode != "copy" or reference_path or external_uri:
            raise ValueError("encrypted objects support storage_mode=copy only")
        if streamed is not None:
            # 6701/N1: ciphertext was written while the body arrived.
            saved = await generic_storage.save_encrypted_from_path(
                **streamed,
                original_filename=original_filename,
                tenant_id=tenant_id or "arkturian",
                mime_type=mime_type,
            )
        else:
            saved = await generic_storage.save_encrypted(
                data=data,
                original_filename=original_filename,
                tenant_id=tenant_id or "arkturian",
                mime_type=mime_type,
            )
    # External mode - file stays on external server, only metadata saved
    elif storage_mode == "external":
        if not external_uri:
            raise ValueError("external_uri is required when storage_mode='external'")

        # Generate a pseudo object_key for the database
        import hashlib
        from datetime import datetime
        hash_suffix = hashlib.sha256(external_uri.encode()).hexdigest()[:8]
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        object_key = f"ext_{timestamp}_{hash_suffix}"

        # Use proxy URL as file_url
        file_url = f"/storage/proxy/PLACEHOLDER"  # Will be updated after object creation

        # Try to determine MIME type from URI or data
        mime_type = "application/octet-stream"
        if data and len(data) > 0:
            import magic
            try:
                mime_type = magic.from_buffer(data, mime=True)
            except:
                pass

        saved = {
            "object_key": object_key,
            "original_filename": original_filename,
            "file_url": file_url,
            "thumbnail_url": None,
            "webview_url": None,
            "mime_type": mime_type,
            "file_size_bytes": len(data) if data else 0,
            "checksum": hashlib.sha256(data if data else b"").hexdigest(),
        }

    # In reference mode, skip saving the original file but still generate thumbnails
    elif storage_mode == "reference":
        if not reference_path:
            raise ValueError("reference_path is required when storage_mode='reference'")

        # Generate thumbnails/variants from the referenced file, but don't copy original
        saved = await generic_storage.save_reference(
            data=data,
            original_filename=original_filename,
            owner_user_id=owner_user_id,
            context=context,
            reference_path=reference_path,
            tenant_id=tenant_id or "arkturian",
            mime_type=mime_type,
        )
    elif streamed is not None:
        # #4329: the body was streamed to disk by the caller, never held in memory.
        saved = await generic_storage.save_from_path(
            **streamed,
            original_filename=original_filename,
            owner_user_id=owner_user_id,
            context=context,
            tenant_id=tenant_id or "arkturian",
            mime_type=mime_type,
        )
    else:
        # Normal copy mode - save everything
        saved = await generic_storage.save(
            data=data,
            original_filename=original_filename,
            owner_user_id=owner_user_id,
            context=context,
            tenant_id=tenant_id or "arkturian",
            mime_type=mime_type,
        )

    # Build metadata_json with thumbnail/webview filenames (URLs are built dynamically)
    metadata = {}
    if saved.get("thumbnail_filename"):
        metadata["thumbnail_filename"] = saved["thumbnail_filename"]
    if saved.get("webview_filename"):
        metadata["webview_filename"] = saved["webview_filename"]

    # Compute expiry if TTL requested
    expires_at = None
    if ttl_hours and ttl_hours > 0:
        from datetime import datetime, timedelta
        expires_at = datetime.utcnow() + timedelta(hours=ttl_hours)

    if encrypted:
        is_public = False
        metadata["private_media"] = True

    storage_obj = StorageObject(
        owner_user_id=owner_user_id,
        tenant_id=tenant_id or "arkturian",
        object_key=saved["object_key"],
        original_filename=saved["original_filename"],
        file_url="",  # URLs are built dynamically - no longer stored
        thumbnail_url=None,  # URLs are built dynamically - no longer stored
        webview_url=None,  # URLs are built dynamically - no longer stored
        mime_type=saved["mime_type"],
        file_size_bytes=saved["file_size_bytes"],
        checksum=saved["checksum"],
        is_public=is_public,
        context=context,
        collection_id=collection_id,
        link_id=link_id,
        # Fall back to the title embedded in the media container (ffprobe
        # format/stream tags) when the uploader didn't pass an explicit title.
        title=title or saved.get("embedded_title"),
        description=description,
        width=saved.get("width"),
        height=saved.get("height"),
        duration_seconds=saved.get("duration_seconds"),
        bit_rate=saved.get("bit_rate"),
        latitude=saved.get("latitude"),
        longitude=saved.get("longitude"),
        metadata_json=metadata,
        storage_mode=storage_mode,
        reference_path=reference_path,
        external_uri=external_uri,
        ai_context_metadata=ai_context_metadata or {},
        expires_at=expires_at,
        origin_tenant=_origin_tenant.trusted(db),  # #3811
    )
    if encrypted:
        for _f in ("encrypted", "enc_kid", "enc_wrapped_dek", "enc_recovery_kid",
                   "enc_wrapped_dek_recovery", "enc_filename", "plain_size"):
            setattr(storage_obj, _f, saved[_f])
    db.add(storage_obj)
    db.commit()
    db.refresh(storage_obj)

    # Update file_url with actual object ID for external mode
    if storage_mode == "external":
        # Use public share.arkturian.com proxy for external URIs
        storage_obj.file_url = f"https://share.arkturian.com/proxy.php?id={storage_obj.id}"
        db.commit()
        db.refresh(storage_obj)

    return storage_obj


async def update_file_and_record(
    db: Session,
    *,
    storage_obj: StorageObject,
    data: bytes,
    context: Optional[str] = None,
) -> StorageObject:
    """Overwrite file via GenericStorageService and update StorageObject row."""
    if getattr(storage_obj, "encrypted", False):
        # #3230: fresh DEK, same object_key; the name is carried over.
        from storage.encryption import decrypt_filename, unwrap_dek
        tenant = storage_obj.tenant_id or "arkturian"
        old_dek, _ = await asyncio.to_thread(unwrap_dek, storage_obj)  # KMS call off the event loop
        name = decrypt_filename(storage_obj.enc_filename, old_dek, object_key=storage_obj.object_key, tenant=tenant) \
            if storage_obj.enc_filename else ""
        upd = await generic_storage.replace_encrypted(storage_obj, data, name)
        for _f, _v in upd.items():
            setattr(storage_obj, _f, _v)
        if context is not None:
            storage_obj.context = context
        db.commit()
        db.refresh(storage_obj)
        return storage_obj
    updated = await generic_storage.update_file(
        storage_obj.object_key,
        data,
        tenant_id=storage_obj.tenant_id or "arkturian"
    )

    storage_obj.file_url = updated["file_url"]
    storage_obj.thumbnail_url = updated.get("thumbnail_url")
    storage_obj.webview_url = updated.get("webview_url")
    # Never let a replace DOWNGRADE the type. libmagic reports markdown, yaml
    # and similar as the generic "text/plain"; overwriting a specific
    # text/markdown with that loses information the object already had and
    # changes how consumers treat the file (3DPresenter, 2026-08-07). Keep the
    # existing type when the freshly detected one is merely the generic
    # fallback for the same family.
    _new_mime = updated["mime_type"]
    _old_mime = storage_obj.mime_type
    _is_downgrade = (
        _new_mime == "text/plain"
        and _old_mime
        and _old_mime != "text/plain"
        and _old_mime.startswith("text/")
    )
    if not _is_downgrade:
        storage_obj.mime_type = _new_mime
    storage_obj.file_size_bytes = updated["file_size_bytes"]
    storage_obj.checksum = updated["checksum"]
    storage_obj.width = updated.get("width")
    storage_obj.height = updated.get("height")
    storage_obj.duration_seconds = updated.get("duration_seconds")
    storage_obj.bit_rate = updated.get("bit_rate")
    if context is not None:
        storage_obj.context = context
    db.commit()
    db.refresh(storage_obj)
    # #6928: frames, variants and converted audio still show the old bytes.
    from storage.cache_files import drop_derivatives
    await asyncio.to_thread(drop_derivatives, storage_obj)  # scans a large folder
    return storage_obj
