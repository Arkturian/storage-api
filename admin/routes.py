from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security.api_key import APIKeyHeader
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import Optional, List
from datetime import datetime
import os
from database import get_db
from auth import get_current_user, is_privileged_admin
from models import StorageObject, User
from pydantic import BaseModel
from storage.service import generic_storage
from config import settings

router = APIRouter()

# --- Admin / service auth for cascade-delete endpoints ---------------------
# Accepts a named per-bot key from ADMIN_API_KEYS ("name:key,name2:key2") or the
# master key (AI_INTERNAL_API_KEY). Returns the caller name for the audit log.
# Convention agreed with Knowledge/SWFME for swfme-api adapter auth (Post #976).
_admin_api_key_header = APIKeyHeader(name="X-API-KEY", auto_error=False)


def _admin_keys() -> dict:
    keys: dict = {}
    for pair in (os.getenv("ADMIN_API_KEYS", "") or "").split(","):
        pair = pair.strip()
        if ":" in pair:
            name, key = pair.split(":", 1)
            if key.strip():
                keys[key.strip()] = name.strip()
    master = _master_key()
    if master:
        keys.setdefault(master, "master")
    return keys


def _master_key() -> Optional[str]:
    # #1960: the admin master is the master key itself. AI_INTERNAL_API_KEY is
    # an outbound credential for api-ai/knowledge and opens nothing here.
    master = settings.API_KEY
    # AP 2.6 / #3027: the built-in default is public; once the switch is on it
    # opens no admin route (same switch as auth.is_privileged_admin).
    from storage.public_default import is_public_default
    if is_public_default(master) and os.getenv("STORAGE_DEFAULT_MASTER_UNPRIVILEGED", "0").strip() == "1":
        return None
    return master or None


def require_admin_key(x_api_key: Optional[str] = Depends(_admin_api_key_header)) -> str:
    caller = _admin_keys().get((x_api_key or "").strip())
    if not caller:
        raise HTTPException(status_code=401, detail="admin/service key required")
    return caller


def require_master_key(x_api_key: Optional[str] = Depends(_admin_api_key_header)) -> str:
    """Only the instance's master key itself (#5584, review M1).

    Named keys from ADMIN_API_KEYS serve bots (cascade delete) and get 403;
    the comparison is on the key, never on its name, so a named key called
    "master" does not pass. Unknown keys get 401 like require_admin_key."""
    import hmac

    presented = (x_api_key or "").strip()
    master = _master_key()
    if master and presented and hmac.compare_digest(presented.encode(), master.encode()):
        return "master"
    if presented and presented in _admin_keys():
        raise HTTPException(status_code=403, detail={"error": "only the instance's master key may transfer ownership",
                                                     "code": "nur_hauptschluessel"})
    raise HTTPException(status_code=401, detail="admin/service key required")

class UserWithCollections(BaseModel):
    email: str
    display_name: str
    collection_count: int
    tenant_id: str

class CollectionInfo(BaseModel):
    id: str
    name: Optional[str]
    item_count: int
    owner_email: Optional[str] = None

class CollectionSearchResult(BaseModel):
    collection_id: str
    item_count: int
    owner_email: Optional[str] = None
    owner_display_name: Optional[str] = None
    tenant_id: str

@router.get("/users-with-collections", response_model=List[UserWithCollections])
def get_users_with_collections(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all users who have collections in storage"""
    if not is_privileged_admin(current_user, db):  # #2911
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Query users who have storage objects with collection_id, grouped by tenant
    users_with_collections = db.query(
        User.email,
        User.display_name,
        StorageObject.tenant_id,
        func.count(func.distinct(StorageObject.collection_id)).label('collection_count')
    ).join(
        StorageObject, User.id == StorageObject.owner_user_id
    ).filter(
        StorageObject.collection_id.isnot(None),
        StorageObject.collection_id != ""
    ).group_by(
        User.id, User.email, User.display_name, StorageObject.tenant_id
    ).having(
        func.count(func.distinct(StorageObject.collection_id)) > 0
    ).order_by(
        StorageObject.tenant_id, User.email
    ).all()

    return [
        UserWithCollections(
            email=user.email,
            display_name=user.display_name,
            collection_count=user.collection_count,
            tenant_id=user.tenant_id
        )
        for user in users_with_collections
    ]

@router.get("/collections", response_model=List[CollectionInfo])
def get_collections_for_user(
    user_email: Optional[str] = Query(None),
    public_only: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get collections for a specific user or public collections"""
    if not is_privileged_admin(current_user, db):  # #2911
        raise HTTPException(status_code=403, detail="Admin access required")
    
    if public_only:
        # Get collections with no owner (public)
        collections_query = db.query(
            StorageObject.collection_id,
            func.count(StorageObject.id).label('item_count')
        ).filter(
            StorageObject.collection_id.isnot(None),
            StorageObject.collection_id != "",
            StorageObject.owner_user_id.is_(None)
        ).group_by(
            StorageObject.collection_id
        )
    elif user_email:
        # Find the user
        user = db.query(User).filter(User.email == user_email).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Get collections for this user
        collections_query = db.query(
            StorageObject.collection_id,
            func.count(StorageObject.id).label('item_count')
        ).filter(
            StorageObject.collection_id.isnot(None),
            StorageObject.collection_id != "",
            StorageObject.owner_user_id == user.id
        ).group_by(
            StorageObject.collection_id
        )
    else:
        raise HTTPException(status_code=400, detail="Either user_email or public_only must be specified")
    
    collections = collections_query.order_by(StorageObject.collection_id).all()
    
    return [
        CollectionInfo(
            id=collection.collection_id,
            name=collection.collection_id,  # Using ID as name since we don't store names separately
            item_count=collection.item_count,
            owner_email=user_email if not public_only else None
        )
        for collection in collections
    ]


@router.get("/collections/search", response_model=List[CollectionSearchResult])
def search_collections(
    query: str = Query(..., min_length=1, description="Search query for collection name"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Search for collections across all tenants and users by collection name"""
    if not is_privileged_admin(current_user, db):  # #2911
        raise HTTPException(status_code=403, detail="Admin access required")

    # Search for collections with name matching the query (case-insensitive)
    # Join with User to get owner information
    results = db.query(
        StorageObject.collection_id,
        StorageObject.tenant_id,
        func.count(StorageObject.id).label('item_count'),
        User.email.label('owner_email'),
        User.display_name.label('owner_display_name')
    ).outerjoin(
        User, StorageObject.owner_user_id == User.id
    ).filter(
        StorageObject.collection_id.isnot(None),
        StorageObject.collection_id != "",
        StorageObject.collection_id.ilike(f"%{query}%")  # Case-insensitive partial match
    ).group_by(
        StorageObject.collection_id,
        StorageObject.tenant_id,
        User.email,
        User.display_name
    ).order_by(
        StorageObject.tenant_id,
        StorageObject.collection_id
    ).all()

    return [
        CollectionSearchResult(
            collection_id=result.collection_id,
            item_count=result.item_count,
            owner_email=result.owner_email,
            owner_display_name=result.owner_display_name,
            tenant_id=result.tenant_id
        )
        for result in results
    ]


class CleanupResponse(BaseModel):
    deleted_count: int
    message: str


class CleanupByCollectionRequest(BaseModel):
    collection_id: str


class CleanupByUserRequest(BaseModel):
    user_email: str


class CleanupByAgeRequest(BaseModel):
    days: int


@router.post("/cleanup/by-collection", response_model=CleanupResponse)
def cleanup_by_collection(
    request: CleanupByCollectionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete all storage objects within a specific collection"""
    if not is_privileged_admin(current_user, db):  # #2911
        raise HTTPException(status_code=403, detail="Admin access required")

    return purge_objects_by_collection(db, request.collection_id)


@router.post("/cleanup/by-user", response_model=CleanupResponse)
def cleanup_by_user(
    request: CleanupByUserRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete all storage objects owned by a specific user"""
    if not is_privileged_admin(current_user, db):  # #2911
        raise HTTPException(status_code=403, detail="Admin access required")

    try:
        return purge_objects_by_user_email(db, request.user_email)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/cleanup/by-age", response_model=CleanupResponse)
def cleanup_by_age(
    request: CleanupByAgeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete storage objects older than specified days"""
    if not is_privileged_admin(current_user, db):  # #2911
        raise HTTPException(status_code=403, detail="Admin access required")

    return cleanup_objects_older_than(db, request.days)


def cleanup_objects_older_than(db: Session, days: int) -> CleanupResponse:
    """Delete storage objects older than specified days"""
    from datetime import datetime, timedelta
    
    cutoff_date = datetime.utcnow() - timedelta(days=days)
    
    # Get objects to delete
    objects_to_delete = db.query(StorageObject).filter(
        StorageObject.created_at < cutoff_date
    ).all()
    
    deleted_count = len(objects_to_delete)
    
    # Delete files and database records
    for obj in objects_to_delete:
        # Delete file and all associated assets (thumbnails, webview, HLS)
        # The generic_storage.delete() method calls _delete_physical_assets()
        # which handles deletion of all derived files
        try:
            generic_storage.delete(obj.object_key, obj.tenant_id)
        except Exception as e:
            print(f"Error deleting file {obj.object_key}: {e}")

        # Delete database record
        db.delete(obj)
    
    db.commit()
    
    return CleanupResponse(
        deleted_count=deleted_count,
        message=f"Deleted {deleted_count} objects older than {days} days"
    )


def purge_objects_by_user_email(db: Session, email: str) -> CleanupResponse:
    """Delete all storage objects owned by a specific user email"""
    # Find the user
    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise ValueError(f"User with email {email} not found")
    
    # Get objects to delete
    objects_to_delete = db.query(StorageObject).filter(
        StorageObject.owner_user_id == user.id
    ).all()
    
    deleted_count = len(objects_to_delete)
    
    # Delete files and database records
    for obj in objects_to_delete:
        # Delete file and all associated assets (thumbnails, webview, HLS)
        # The generic_storage.delete() method calls _delete_physical_assets()
        # which handles deletion of all derived files
        try:
            generic_storage.delete(obj.object_key, obj.tenant_id)
        except Exception as e:
            print(f"Error deleting file {obj.object_key}: {e}")

        # Delete database record
        db.delete(obj)
    
    db.commit()
    
    return CleanupResponse(
        deleted_count=deleted_count,
        message=f"Deleted {deleted_count} objects from user {email}"
    )


def purge_objects_by_collection(db: Session, collection_id: str) -> CleanupResponse:
    """Delete all storage objects within a specific collection"""
    # Get objects to delete
    objects_to_delete = db.query(StorageObject).filter(
        StorageObject.collection_id == collection_id
    ).all()
    
    deleted_count = len(objects_to_delete)
    
    # Delete files and database records
    for obj in objects_to_delete:
        # Delete file and all associated assets (thumbnails, webview, HLS)
        # The generic_storage.delete() method calls _delete_physical_assets()
        # which handles deletion of all derived files
        try:
            generic_storage.delete(obj.object_key, obj.tenant_id)
        except Exception as e:
            print(f"Error deleting file {obj.object_key}: {e}")

        # Delete database record
        db.delete(obj)
    
    db.commit()
    
    return CleanupResponse(
        deleted_count=deleted_count,
        message=f"Deleted {deleted_count} objects from collection {collection_id}"
    )

# ===========================================================================
# Two-Phase / Cascade-Delete endpoints (source-service side for swfme-api)
# Path prefix /admin → these are /admin/storage/{asset_id}/...
# ===========================================================================

@router.post("/storage/{asset_id}/tombstone")
def tombstone_asset(
    asset_id: int,
    db: Session = Depends(get_db),
    caller: str = Depends(require_admin_key),
):
    """Soft-delete: mark the asset tombstoned. Media endpoint then 404s, but the
    bytes stay intact so the cascade saga can untombstone (compensate) before the
    final hard-delete. Idempotent."""
    obj = db.query(StorageObject).filter(StorageObject.id == asset_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="asset not found")
    if obj.tombstoned_at is None:
        obj.tombstoned_at = datetime.utcnow()
        db.commit()
    print(f"🪦 tombstone asset {asset_id} by {caller}")
    return {"asset_id": asset_id, "tombstoned": True,
            "tombstoned_at": obj.tombstoned_at.isoformat(), "by": caller}


@router.post("/storage/{asset_id}/untombstone")
def untombstone_asset(
    asset_id: int,
    db: Session = Depends(get_db),
    caller: str = Depends(require_admin_key),
):
    """Saga compensation: revoke the tombstone — asset becomes servable again."""
    obj = db.query(StorageObject).filter(StorageObject.id == asset_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="asset not found")
    obj.tombstoned_at = None
    db.commit()
    print(f"♻️  untombstone asset {asset_id} by {caller} (saga compensation)")
    return {"asset_id": asset_id, "tombstoned": False, "by": caller}


@router.delete("/storage/{asset_id}/hard-delete")
def hard_delete_asset(
    asset_id: int,
    force: bool = Query(False, description="Skip the tombstone-first invariant (direct admin delete)"),
    db: Session = Depends(get_db),
    caller: str = Depends(require_admin_key),
):
    """Final, irreversible local removal: file + all derivatives + ChromaDB
    embedding + DB row (delegates to the existing _perform_delete). The cascade
    workflow calls this LAST, after all downstream purge_refs have acked.

    Enforces the two-phase invariant: the asset must be tombstoned first (so all
    serving paths already 404 before the bytes vanish — no concurrent-read race
    during the unlink). Pass ?force=true to bypass for a direct admin delete."""
    obj = db.query(StorageObject).filter(StorageObject.id == asset_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="asset not found")
    if obj.tombstoned_at is None and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "tombstone_required",
                "code": "not_tombstoned",
                "remediation": f"POST /admin/storage/{asset_id}/tombstone first, or retry this DELETE with ?force=true",
            },
        )
    from storage.routes import _perform_delete
    result = _perform_delete(asset_id, db, owner_user_id=obj.owner_user_id or 0, is_admin=True)
    print(f"🗑️  hard-delete asset {asset_id} by {caller}")
    return {"asset_id": asset_id, "hard_deleted": True, "by": caller, "local": result}


@router.get("/storage/{asset_id}/blast-radius")
def blast_radius(
    asset_id: int,
    downstream: bool = Query(True, description="Also aggregate downstream consumer refs"),
    db: Session = Depends(get_db),
    caller: str = Depends(require_admin_key),
):
    """Dry-run: what a hard-delete would remove. Local artifacts + (optional)
    aggregated downstream refs from artrack/knowledge. Mutates nothing."""
    obj = db.query(StorageObject).filter(StorageObject.id == asset_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="asset not found")
    local = {
        "object_row": True,
        "file_bytes": bool(obj.object_key) and obj.storage_mode != "external",
        "mime_type": obj.mime_type,
        "has_hls_transcode": bool(obj.hls_url),
        "embedding": True,
        "tombstoned": obj.tombstoned_at is not None,
    }
    radius = {"asset_id": asset_id, "local": local, "downstream": {}}
    if downstream:
        import httpx
        # #1960: never send the master to another service.
        key = os.getenv("AI_INTERNAL_API_KEY") or ""
        # ARTrack gets its own outbound key (Issue #2385): after the ARTrack
        # master rotation the shared value no longer authenticates there.
        # Same variable as _notify_artrack_storage_deleted in storage/routes.py.
        artrack_key = os.getenv("ARTRACK_API_KEY") or key
        targets = {
            "artrack": (f"{os.getenv('ARTRACK_API_URL', 'https://api-artrack.arkturian.com')}/admin/storage/{asset_id}/refs", artrack_key),
            "knowledge": (f"{os.getenv('KNOWLEDGE_API_URL', 'https://knowledge-api.arkturian.com')}/admin/refs/storage/{asset_id}", key),
        }
        for name, (url, target_key) in targets.items():
            try:
                with httpx.Client(timeout=8.0) as c:
                    r = c.get(url, headers={"X-API-KEY": target_key})
                    radius["downstream"][name] = {
                        "status": r.status_code,
                        "refs": (r.json() if r.status_code == 200 else None),
                    }
            except Exception as e:  # noqa: BLE001
                radius["downstream"][name] = {"error": str(e)}
    return radius


# ===========================================================================
# Ownership transfer (#5584). Logic in storage/eigentum.py.
# ===========================================================================

class EigentumRequest(BaseModel):
    tenant: str
    owner_email: str
    link_id: Optional[str] = None
    ids: Optional[List[int]] = None
    grund: Optional[str] = None
    dry_run: bool = False


def _zielkonto():
    """The target-account check; tests replace this factory."""
    from storage.eigentum import zielkonto_ueber_auth_api
    return zielkonto_ueber_auth_api()


@router.post("/storage/eigentum")
async def eigentum_uebertragen(
    payload: EigentumRequest,
    db: Session = Depends(get_db),
    caller: str = Depends(require_master_key),
):
    """Give existing objects a new owner, keeping IDs, bytes and grants (#5584).

    Only the instance's master key (named admin keys of bots get 403). Objects by link_id or by ID list (at most
    1000, all of one tenant). The target must be an active person of this
    instance's auth-api; a missing storage user is created the regular way.
    Encrypted objects are never moved, and a private target gets no plaintext
    objects. Every change is logged in storage_eigentum_log. dry_run returns
    the plan without changing anything.
    """
    from storage import eigentum

    try:
        erg = await eigentum.uebertragen(
            db, tenant=payload.tenant, owner_email=payload.owner_email, durch=caller,
            zielkonto=_zielkonto(), link_id=payload.link_id, ids=payload.ids,
            grund=payload.grund, dry_run=payload.dry_run)
    except eigentum.EigentumFehler as exc:
        raise HTTPException(status_code=exc.status, detail={"error": exc.text, "code": exc.code, **exc.daten})
    print(f"eigentum: {len(erg.uebertragen)} objects of tenant {payload.tenant} -> user {erg.owner_user_id} "
          f"by {caller}{' (dry run)' if erg.dry_run else ''}", flush=True)
    return erg.als_dict()
