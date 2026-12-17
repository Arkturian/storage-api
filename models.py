from sqlalchemy import BigInteger, Column, LargeBinary, Integer, String, Boolean, Float, Text, DateTime, ForeignKey, JSON, Index, UniqueConstraint
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship
from datetime import datetime
from pydantic import BaseModel, field_serializer
from typing import Optional, List, Dict, Any
from enum import Enum

Base = declarative_base()


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(String(50), primary_key=True)
    display_name = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True)
    is_system = Column(Boolean, default=False)
    default_api_key = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    api_keys = relationship("TenantAPIKey", back_populates="tenant", cascade="all, delete-orphan")


class TenantAPIKey(Base):
    __tablename__ = "tenant_api_keys"

    api_key = Column(String, primary_key=True)
    tenant_id = Column(String(50), ForeignKey("tenants.id"), index=True, nullable=False)
    label = Column(String(255), nullable=True)
    is_active = Column(Boolean, default=True)
    # Service keys may act on behalf of a user via X-On-Behalf-Of. Off by
    # default: an ordinary tenant key must never be able to impersonate.
    is_service = Column(Boolean, default=False, nullable=True)
    # Comma-separated tenants this (service) key may mint signed read links
    # for via POST /storage/sign (Post 5235). NULL = no signing right.
    sign_tenants = Column(String(500), nullable=True)
    # Optional narrowing of sign_tenants: comma-separated EXACT scopes this
    # key may sign (no wildcards). NULL = every scope of its sign_tenants.
    # A key with sign_scopes may only sign: it cannot move, share, unshare or
    # look up grants, since those act on arbitrary scopes (Post 5764).
    sign_scopes = Column(String(1000), nullable=True)
    # #3627: a key that may call POST /storage/sign and nothing else, for every
    # scope of its sign_tenants. For callers whose scopes are not known up
    # front (comm-api signs per agent and per message), so sign_scopes cannot
    # express it. Enforced by the sign_only_keys middleware in main.py.
    sign_only = Column(Boolean, default=False, nullable=True)
    # #3631: name of a positive route list (storage/route_profiles.py). NULL =
    # no list. An unknown name allows nothing. Set by ops only.
    route_profile = Column(String(40), nullable=True)
    # #1960 (variant 3): a key that authenticates AS an existing account,
    # typically system@api for the MCP gateway or cloud-api, so ownership of
    # their uploads stays intact — but never as an operator. Only the real
    # master (settings.API_KEY) makes system@api an operator. Set by ops only.
    acts_as_email = Column(String(255), nullable=True)
    # #1960: the one right transcoding needs — attach an HLS result to a video
    # it does not own. Nothing else (no operator, no admin routes).
    may_attach_hls = Column(Boolean, default=False, nullable=True)
    # #1960: upload on behalf of another owner (owner_email), e.g. api-ai's
    # images for their requester. Nothing else.
    may_set_owner = Column(Boolean, default=False, nullable=True)
    # #3230: the MCP gateway sets X-Grant-Scope-Restrict from a verified agent
    # JWT. Only a key with this flag may use that header to reach an encrypted
    # object owned by a shared service account (system@api); for every other
    # key the header still only takes visibility away. Set by ops only.
    may_assert_scope = Column(Boolean, default=False, nullable=True)
    # #4007: may mark new uploads with X-Caller-Tenant (origin_tenant) and
    # nothing else, e.g. cloud-api for portal uploads of a customer's human.
    # Unlike may_assert_scope it opens no encrypted or granted reads.
    may_assert_origin = Column(Boolean, default=False, nullable=True)
    # 6701/I32: may assure X-Mensch-Direkt, i.e. that the person of
    # X-On-Behalf-Of acts herself in the portal (cloud-api's portal key only;
    # its agent routes never set the header). Opens the plaintext copy of an
    # own encrypted image and nothing else. Set by ops only.
    may_assert_mensch = Column(Boolean, default=False, nullable=True)
    # #3230: may mint signed links for encrypted objects (cloud-api's signing
    # key). Other signing keys keep signing everything else. Set by ops only.
    may_sign_encrypted = Column(Boolean, default=False, nullable=True)
    # 6689/I2: target kinds this key may publish an own file to via
    # /grants/share, comma list (content-post, chat). Replaces the #3319 flag
    # may_publish_to_post; the migration copies that flag once and leaves the
    # old column in place for the previous release (storage/scope_rules.py).
    publish_families = Column(String(200), nullable=True)
    # #3329: may create share links for an agent's own file (cloud-api)
    may_create_share_links = Column(Boolean, default=False, nullable=True)
    # #3329: may sign personal/intern objects without a grant (cloud-api, which
    # has checked that the reader is signed in, and to which tenant)
    may_sign_intern = Column(Boolean, default=False, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_used_at = Column(DateTime, nullable=True)

    tenant = relationship("Tenant", back_populates="api_keys")

    @property
    def is_sign_only(self) -> bool:
        """May call POST /storage/sign and nothing else (Post 5764, #3627).

        A key with a route profile is governed by that positive list instead;
        its sign_scopes still narrow what it may sign (project-uploader).
        sign_only always wins."""
        if self.sign_only:
            return True
        return self.sign_scopes is not None and self.route_profile is None



class MediaGrant(Base):
    """An object bound to a scope (e.g. "content-post:5226") by its owner.

    POST /storage/sign only signs non-public objects that carry a grant for
    the requested scope. Created only by the owner's real identity (service
    key + X-On-Behalf-Of) or a real admin — never by a tenant key — so
    putting a foreign id into a post does not make it signable (Post 5235).
    """
    __tablename__ = "media_grants"
    __table_args__ = (UniqueConstraint("object_id", "scope", name="uq_media_grant_object_scope"),)

    id = Column(Integer, primary_key=True)
    object_id = Column(Integer, index=True, nullable=False)
    scope = Column(String(200), index=True, nullable=False)
    granted_by_user_id = Column(Integer, nullable=False)
    granted_via = Column(String(255), nullable=True)  # service key label or "admin"
    created_at = Column(DateTime, default=datetime.utcnow)


class ShareLink(Base):
    """An unguessable link to one object for people outside (#3329).

    Only the SHA-256 of the token is stored: a dump or backup holds no valid
    link. The token itself appears once, in the answer that created it.
    Works for private objects too, which is the point: what goes out stays
    private (not enumerable by id) and is reachable only with the token.
    """
    __tablename__ = "share_links"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    token_prefix = Column(String(8), nullable=False)  # for logs and listings only
    object_id = Column(Integer, index=True, nullable=False)
    tenant_id = Column(String(100), nullable=False)
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    revoked_by = Column(String(255), nullable=True)


class AbuseReview(Base):
    """An admin's decision on an abuse-check verdict (#3346). No file name,
    no content; the reason is the admin's own text."""
    __tablename__ = "abuse_reviews"

    id = Column(Integer, primary_key=True)
    object_id = Column(Integer, index=True, nullable=False)
    tenant_id = Column(String(100), nullable=True)
    entscheidung = Column(String(16), nullable=False)      # fehlalarm | bestaetigt
    status_vorher = Column(String(16), nullable=True)
    status_nachher = Column(String(16), nullable=True)
    begruendung = Column(Text, nullable=False)
    admin = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


# SQLAlchemy Models
class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    display_name = Column(String)
    password_hash = Column(String)
    api_key = Column(String, unique=True, index=True)
    trust_level = Column(String, default="new_user")  # new_user, trusted, moderator, admin
    device_ids = Column(JSON, default=list)  # List of device IDs

    # Quotas
    storage_bytes_used = Column(Integer, default=0)
    storage_bytes_limit = Column(Integer, default=5368709120)  # 5GB
    uploads_this_month = Column(Integer, default=0)
    upload_limit_per_month = Column(Integer, default=1000)

    created_at = Column(DateTime, default=datetime.utcnow)
    last_active_at = Column(DateTime, default=datetime.utcnow)


class StorageObject(Base):
    __tablename__ = "storage_objects"
    # /storage/list filters tenant + (collection_id | owner | context) with an
    # ORDER BY created_at DESC LIMIT — without these composites SQLite walks the
    # created_at index over the WHOLE table (42k rows) whenever a collection has
    # fewer rows than the limit, which under host load turned into 40s hangs
    # (Unity incident 2026-07-28).
    __table_args__ = (
        Index("ix_storage_tenant_collection_created", "tenant_id", "collection_id", "created_at"),
        Index("ix_storage_tenant_owner_created", "tenant_id", "owner_user_id", "created_at"),
        Index("ix_storage_tenant_context", "tenant_id", "context"),
        Index("ix_storage_tenant_created", "tenant_id", "created_at"),
        # Neu angelegte SQLite-Datenbanken bekommen AUTOINCREMENT (#1943). Bestehende
        # Tabellen aendert create_all nicht — dort schuetzt der before_insert-Waechter
        # unten (_assign_never_reused_id).
        {"sqlite_autoincrement": True},
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id"), index=True)
    object_key = Column(String, unique=True, index=True)
    original_filename = Column(String)
    file_url = Column(String)
    thumbnail_url = Column(String, nullable=True)
    webview_url = Column(String, nullable=True)  # Web-optimized image URL
    mime_type = Column(String)
    file_size_bytes = Column(Integer)
    checksum = Column(String)
    is_public = Column(Boolean, default=False)
    context = Column(String, nullable=True)
    collection_id = Column(String, nullable=True)
    link_id = Column(String, nullable=True, index=True)  # For linking related files together
    title = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    likes = Column(Integer, default=0)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    duration_seconds = Column(Float, nullable=True)
    bit_rate = Column(Integer, nullable=True)
    latitude = Column(Float, nullable=True, index=True)
    longitude = Column(Float, nullable=True, index=True)
    ai_safety_rating = Column(String, nullable=True)
    metadata_json = Column(JSON, default=dict)
    download_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)  # /storage/list default sort
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    expires_at = Column(DateTime, nullable=True, index=True)  # TTL: NULL = never expires

    # AI Analysis Fields
    ai_category = Column(String, nullable=True)
    ai_danger_potential = Column(Integer, nullable=True)  # e.g., 1-10 scale
    ai_quality_score = Column(Integer, nullable=True)  # 0-100 technical/perceptual capture quality (breakdown in ai_context_metadata)
    audio_transcript = Column(Text, nullable=True)  # speech-to-text of the video's audio track (opt-in via transcribe_audio)

    # Enhanced AI Metadata Fields (v2.0)
    ai_title = Column(String(500), nullable=True)  # AI-generated title
    ai_subtitle = Column(Text, nullable=True)      # Instagram-style subtitle
    ai_tags = Column(JSON, nullable=True)          # Array of tags
    ai_collections = Column(JSON, nullable=True)   # Array of collection suggestions
    safety_info = Column(JSON, nullable=True)      # Safety check results

    # HLS Transcoding Fields
    hls_url = Column(String, nullable=True)
    transcoding_status = Column(String, nullable=True)  # pending, processing, completed, failed
    transcoding_progress = Column(Integer, nullable=True)  # 0-100
    transcoding_error = Column(Text, nullable=True)
    transcoded_file_size_bytes = Column(Integer, nullable=True)
    ai_safety_status = Column(String, nullable=True)
    ai_safety_error = Column(Text, nullable=True)

    # Storage Mode Fields (v3.0)
    storage_mode = Column(String, default="copy")  # "copy", "reference", "external" or "upstream" (#6448)
    reference_path = Column(String, nullable=True, index=True)  # Filesystem path when using reference mode
    external_uri = Column(String, nullable=True, index=True)  # External web URI when using external mode
    ai_context_metadata = Column(JSON, nullable=True)  # Context for AI analysis (file_path, semantic hints, etc.)

    # OpenCloud reference objects (#2810, Post 5939). The file id survives a
    # move or rename inside its space; mtime/size detect edits made in OpenCloud.
    # reference_state is "ok" or "missing" — a vanished file never deletes the object.
    opencloud_space_id = Column(String, nullable=True)
    opencloud_file_id = Column(String, nullable=True, index=True)
    reference_mtime_ns = Column(BigInteger, nullable=True)
    reference_size = Column(BigInteger, nullable=True)
    reference_state = Column(String, nullable=True)
    # Path references (#4561): when the bytes behind reference_path last changed.
    reference_changed_at = Column(DateTime, nullable=True)
    # Trusted upstream (#6448): which configured source, which entry in its
    # album, which version of it the stored web version is. Never an address.
    upstream_name = Column(String, nullable=True)
    upstream_asset_id = Column(String, nullable=True, index=True)
    upstream_version = Column(String, nullable=True)

    # Multi-Tenancy (v4.0)
    tenant_id = Column(String(50), default="arkturian", index=True)  # Tenant identifier for multi-tenancy

    # Two-Phase-Delete / Cascade-Delete (v5.0) — soft-delete tombstone. When set,
    # the object is treated as gone (media endpoint 404s) but bytes stay intact
    # so a SWFME cascade-delete saga can untombstone (compensate) before the
    # final hard-delete. NULL = live.
    tombstoned_at = Column(DateTime, nullable=True, index=True)

    # Encrypted objects (#3230, Content post 6192). Only wrapped keys live
    # here; the plaintext DEK exists only in RAM. original_filename carries a
    # placeholder, the real name is enc_filename (HKDF subkey of the DEK).
    encrypted = Column(Boolean, default=False, nullable=False, server_default="0")
    # #3329 (Alex 18.11.): levels between private and public, checked by
    # cloud-api, never served anonymously; always is_public=False.
    #   "personal" = everyone signed in to the object's tenant
    #   "intern"   = everyone signed in to any tenant of this instance
    visibility_level = Column(String(16), nullable=True)
    # #3329 (c): abuse check before an image/video goes public or outside.
    # NULL never required | pending | failed | clear | hit (storage/abuse_check.py)
    abuse_status = Column(String(16), nullable=True)
    public_pending = Column(Boolean, default=False, nullable=False, server_default="0")
    # #3811: home tenant of the caller when the MCP gateway uploads for an agent
    # or person of another tenant. The object itself stays in the gateway's
    # tenant; this only makes customer files findable, exportable and erasable.
    # Set by the server from X-Caller-Tenant (only from a may_assert_scope key).
    origin_tenant = Column(String(64), nullable=True, index=True)
    enc_kid = Column(String, nullable=True)
    enc_wrapped_dek = Column(LargeBinary, nullable=True)
    enc_recovery_kid = Column(String, nullable=True)
    enc_wrapped_dek_recovery = Column(LargeBinary, nullable=True)
    enc_filename = Column(Text, nullable=True)
    plain_size = Column(BigInteger, nullable=True)


class StorageDecryptLog(Base):
    """One row per (object, principal, route) and 5-minute window (#3230)."""
    __tablename__ = "storage_decrypt_log"

    id = Column(Integer, primary_key=True)
    object_id = Column(Integer, index=True, nullable=False)
    principal = Column(String, nullable=False)
    via = Column(String, nullable=False)
    ip = Column(String, nullable=True)
    first_at = Column(DateTime, default=datetime.utcnow, index=True)
    last_at = Column(DateTime, default=datetime.utcnow)
    requests = Column(Integer, default=1)
    range_min = Column(BigInteger, nullable=True)
    range_max = Column(BigInteger, nullable=True)


class LinkSitzungEnde(Base):
    """A signer's session whose bound links no longer open (7038/I3).

    Only the SHA-256 of the handle, kept as long as a link can live
    (storage/link_sitzung.py)."""
    __tablename__ = "link_sitzung_ende"

    sitzung_hash = Column(String(64), primary_key=True)
    beendet_am = Column(Float, nullable=False, index=True)
    durch = Column(String, nullable=True)


class StorageEigentumLog(Base):
    """One ownership change of a storage object (#5584).

    Written in the same transaction as the change by the admin transfer
    (storage/eigentum.py): which object, old and new owner (id and address at
    that moment), who (admin key name), why and when. Rows are never updated."""
    __tablename__ = "storage_eigentum_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    object_id = Column(Integer, nullable=False, index=True)
    tenant_id = Column(String, nullable=False)
    alt_owner_id = Column(Integer, nullable=True)
    alt_owner_email = Column(String, nullable=True)
    neu_owner_id = Column(Integer, nullable=False)
    neu_owner_email = Column(String, nullable=False)
    durch = Column(String, nullable=False)
    grund = Column(String, nullable=True)
    am = Column(DateTime, nullable=False, default=datetime.utcnow)


class AsyncTask(Base):
    __tablename__ = "async_tasks"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(String, unique=True, index=True)
    object_id = Column(Integer, ForeignKey("storage_objects.id"), index=True)
    status = Column(String, default="queued")  # queued, processing, completed, failed
    mode = Column(String, default="quality")  # fast, quality
    current_phase = Column(String, nullable=True)  # safety_check, ai_analysis, building_knowledge_graph, etc.
    progress = Column(Integer, default=0)  # 0-100
    error = Column(Text, nullable=True)
    result = Column(Text, nullable=True)  # JSON string
    created_at = Column(DateTime, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)


# Pydantic Models for API
# #7368: earlier share names (storage/share_names.py). Kept in the row so links
# handed out before a rename keep working, never shown in an answer: an old
# file name may hold what a rename meant to remove.
FREIGABE_NAMEN_KEY = "freigabe_namen"


class StorageObjectResponse(BaseModel):
    id: int
    owner_user_id: Optional[int] = None  # Some legacy objects have no owner
    object_key: str
    original_filename: str
    file_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    webview_url: Optional[str] = None
    share_url: Optional[str] = None  # public objects only: readable link on the share host
    visibility_level: Optional[str] = None  # #3329: "personal" (tenant) | "intern" (instance) | None
    abuse_status: Optional[str] = None  # #3329 (c): pending | failed | clear | hit; NULL = never required
    public_pending: bool = False  # #3329 (c): asked to go public, waiting for a clean abuse check
    origin_tenant: Optional[str] = None  # #3811/#4007: home tenant marked on upload; never shown keyless
    grant_scope: Optional[str] = None  # upload/fetch: scope bound in this request; GET /objects/{id}: all bound scopes, owner/admin only (#2568)
    mime_type: str
    file_size_bytes: int
    checksum: Optional[str] = None
    is_public: bool
    context: Optional[str] = None
    collection_id: Optional[str] = None
    link_id: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    likes: int
    width: Optional[int] = None
    height: Optional[int] = None
    duration_seconds: Optional[float] = None
    bit_rate: Optional[int] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    ai_safety_rating: Optional[str] = None
    metadata_json: Optional[Dict[str, Any]] = None
    download_count: int
    created_at: datetime
    updated_at: datetime
    expires_at: Optional[datetime] = None  # TTL: NULL = never expires
    ai_category: Optional[str] = None
    ai_danger_potential: Optional[int] = None
    ai_quality_score: Optional[int] = None  # 0-100 capture quality (app decides what to publish)
    audio_transcript: Optional[str] = None  # transcript of the video's spoken audio (opt-in)
    ai_title: Optional[str] = None
    ai_subtitle: Optional[str] = None
    ai_tags: Optional[List[str]] = None
    ai_collections: Optional[List[str]] = None
    safety_info: Optional[Dict[str, Any]] = None
    hls_url: Optional[str] = None
    transcoding_status: Optional[str] = None
    transcoding_progress: Optional[int] = None
    transcoding_error: Optional[str] = None
    transcoded_file_size_bytes: Optional[int] = None
    ai_safety_status: Optional[str] = None
    ai_safety_error: Optional[str] = None
    storage_mode: str = "copy"
    reference_path: Optional[str] = None
    external_uri: Optional[str] = None
    reference_state: Optional[str] = None  # #4561: "ok" | "missing" for reference objects
    reference_changed_at: Optional[datetime] = None  # #4561: last change of the referenced bytes
    upstream_name: Optional[str] = None  # #6448: configured source of an upstream object
    ai_context_metadata: Optional[Dict[str, Any]] = None
    tenant_id: str = "arkturian"
    owner_email: Optional[str] = None  # Populated from join in search queries
    encrypted: bool = False  # #3230; wrapped keys are never part of a response
    expires_at: Optional[datetime] = None  # TTL: NULL = never expires, future datetime = scheduled purge

    class Config:
        from_attributes = True

    @field_serializer("metadata_json")
    def _without_server_keys(self, md: Optional[Dict[str, Any]]):
        # #7368: serialized, so it holds however metadata_json was filled or assigned.
        if isinstance(md, dict) and FREIGABE_NAMEN_KEY in md:
            return {k: v for k, v in md.items() if k != FREIGABE_NAMEN_KEY}
        return md


class StorageListResponse(BaseModel):
    items: List[StorageObjectResponse]
    total: int
    limit: int
    offset: int


class UserResponse(BaseModel):
    id: int
    email: str
    display_name: str
    trust_level: str
    created_at: datetime

    class Config:
        from_attributes = True



# ── Nummern werden nie wiederverwendet (#1943) ─────────────────────────────────
#
# `id INTEGER PRIMARY KEY` OHNE AUTOINCREMENT vergibt in SQLite max(id)+1. Wer die
# HOECHSTEN Zeilen loescht, gibt ihre Nummern frei: am 18.09.2026 auf pdrei
# wurden vier Ausweisbilder (media/1549-1552) um 07:45 geloescht und die Nummern
# um 08:03 an Zahlungslisten eines anderen Agenten neu vergeben. Eine media-ID
# ist aber eine Fundstelle — in Posts, Issues, Manifesten — und muss fuer immer
# denselben Inhalt meinen (vgl. #772 Upload-Unveraenderlichkeit). Der zentrale
# Speicher auf arkserver hatte dasselbe Schema.
#
# SQLite kann AUTOINCREMENT nicht nachtraeglich per ALTER setzen, ein Umbau der
# Tabelle braeuchte eine Auszeit aller Worker. Stattdessen fuehrt eine
# Hochwassermarke je Tabelle Buch; sie wird im SELBEN Schreibvorgang wie der
# Insert fortgeschrieben. Das UPDATE nimmt die Schreibsperre (SQLite) bzw. die
# Zeilensperre (PostgreSQL) — zwei gleichzeitige Uploads aus verschiedenen
# Prozessen bekommen also verschiedene Nummern, und nie eine schon vergebene.
# Beim ersten Einsatz startet die Marke bei max(id): Nummern, die VOR dem Einsatz
# frei wurden, sind damit nicht mehr zu retten — alles danach schon.

from sqlalchemy import event as _sa_event, text as _sa_text

_HWM_TABLE = "id_high_water"
_hwm_ready: set = set()


def _hwm_next(connection, table: str) -> int:
    key = id(connection.engine)
    if key not in _hwm_ready:
        connection.execute(_sa_text(
            f"CREATE TABLE IF NOT EXISTS {_HWM_TABLE} (tbl VARCHAR(64) PRIMARY KEY, hwm BIGINT NOT NULL)"))
        _hwm_ready.add(key)
    groesser = "GREATEST" if connection.dialect.name == "postgresql" else "MAX"
    connection.execute(_sa_text(
        f"INSERT INTO {_HWM_TABLE} (tbl, hwm) SELECT :t, 0 "
        f"WHERE NOT EXISTS (SELECT 1 FROM {_HWM_TABLE} WHERE tbl = :t)"), {"t": table})
    connection.execute(_sa_text(
        f"UPDATE {_HWM_TABLE} SET hwm = {groesser}(hwm, COALESCE((SELECT MAX(id) FROM {table}), 0)) + 1 "
        f"WHERE tbl = :t"), {"t": table})
    return int(connection.execute(_sa_text(
        f"SELECT hwm FROM {_HWM_TABLE} WHERE tbl = :t"), {"t": table}).scalar())


@_sa_event.listens_for(StorageObject, "before_insert")
def _assign_never_reused_id(mapper, connection, target):
    if target.id is None:
        target.id = _hwm_next(connection, StorageObject.__tablename__)


# Aeltere Datenbanken ohne media_grants: dort gibt es nichts zu entfernen, und
# das Loeschen darf daran nicht scheitern (test_id_no_reuse, Altschema).
_grants_tabelle: dict = {}


@_sa_event.listens_for(StorageObject, "after_delete")
def _grants_mit_loeschen(mapper, connection, target):
    """Bindungen gehen mit dem Objekt (ELE 24.10.2026).

    media_grants hat keinen Fremdschluessel; DELETE und cleanup_expired liessen
    die Zeilen als Waisen stehen. Hier, nicht in jedem Loeschweg: so greift es
    auch fuer kaskadierte Kinder und kuenftige Pfade.
    """
    key = id(connection.engine)
    if key not in _grants_tabelle:
        from sqlalchemy import inspect as _sa_inspect
        _grants_tabelle[key] = _sa_inspect(connection).has_table(MediaGrant.__tablename__)
    if _grants_tabelle[key]:
        connection.execute(MediaGrant.__table__.delete().where(MediaGrant.object_id == target.id))
    skey = ("share_links", key)
    if skey not in _grants_tabelle:
        from sqlalchemy import inspect as _sa_inspect
        _grants_tabelle[skey] = _sa_inspect(connection).has_table(ShareLink.__tablename__)
    if _grants_tabelle[skey]:
        connection.execute(ShareLink.__table__.delete().where(ShareLink.object_id == target.id))


def delete_grants_for(db, object_ids) -> int:
    """Drop media_grants of objects removed by a bulk Query.delete(), which
    bypasses the after_delete event above (#3031)."""
    ids = [int(i) for i in (object_ids or [])]
    if not ids:
        return 0
    n = db.query(MediaGrant).filter(MediaGrant.object_id.in_(ids)).delete(synchronize_session=False)
    try:
        db.query(ShareLink).filter(ShareLink.object_id.in_(ids)).delete(synchronize_session=False)  # #3329
    except Exception:
        pass  # older schema without share_links
    return n
