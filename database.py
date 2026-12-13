from sqlalchemy import create_engine, MetaData, text, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from databases import Database
import os
from config import settings

# Import Base from models (will be defined there)
# We'll import this after models.py is created
Base = None  # Will be set after models import

# Database setup
_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "20"))
_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "40"))
_POOL_TIMEOUT = int(os.getenv("DB_POOL_TIMEOUT", "10"))
_POOL_RECYCLE = int(os.getenv("DB_POOL_RECYCLE", "1800"))
_ECHO_POOL = os.getenv("DB_ECHO_POOL", "false").lower() == "true"

engine = create_engine(
    settings.DATABASE_URL,
    pool_size=_POOL_SIZE,
    max_overflow=_MAX_OVERFLOW,
    pool_timeout=_POOL_TIMEOUT,
    pool_recycle=_POOL_RECYCLE,
    pool_pre_ping=True,
    echo_pool='debug' if _ECHO_POOL else False,
    connect_args={"check_same_thread": False} if settings.DATABASE_URL.startswith("sqlite") else {}
)

# Enable WAL and reasonable SQLite pragmas to improve concurrent access
if settings.DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        try:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.close()
        except Exception:
            # Best-effort; do not crash if pragmas fail
            pass

# Create async database instance
_ASYNC_MIN_SIZE = int(os.getenv("DB_ASYNC_MIN_SIZE", "1"))
_ASYNC_MAX_SIZE = int(os.getenv("DB_ASYNC_MAX_SIZE", "10"))
database = Database(settings.DATABASE_URL, min_size=_ASYNC_MIN_SIZE, max_size=_ASYNC_MAX_SIZE)

# Session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def create_tables():
    """Create all database tables"""
    from models import Base  # Import here to avoid circular dependency
    try:
        Base.metadata.create_all(bind=engine)
    except OperationalError as exc:
        message = str(exc).lower()
        # Ignore concurrent creation attempts when tables already exist (SQLite multi-worker startup)
        if "already exists" in message:
            print(f"Info: Ignoring table creation race condition: {exc}")
        else:
            raise

def get_db():
    """Database dependency for FastAPI"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

_TENANT_KEY_COLUMNS = (
    ("is_service", "BOOLEAN DEFAULT 0"),
    ("sign_tenants", "VARCHAR(500)"),
    ("sign_scopes", "VARCHAR(1000)"),
    ("sign_only", "BOOLEAN DEFAULT 0"),
    ("route_profile", "VARCHAR(40)"),
    ("acts_as_email", "VARCHAR(255)"),
    ("may_attach_hls", "BOOLEAN DEFAULT 0"),
    ("may_set_owner", "BOOLEAN DEFAULT 0"),
    ("may_assert_scope", "BOOLEAN DEFAULT 0"),
    ("may_sign_encrypted", "BOOLEAN DEFAULT 0"),
    ("publish_families", "VARCHAR(200)"),
    ("may_create_share_links", "BOOLEAN DEFAULT 0"),
    ("may_sign_intern", "BOOLEAN DEFAULT 0"),
    ("may_assert_origin", "BOOLEAN DEFAULT 0"),
    ("may_assert_mensch", "BOOLEAN DEFAULT 0"),
)


def migrate_tenant_api_keys(conn) -> None:
    """Add missing tenant_api_keys columns (SQLite, idempotent).

    Must run BEFORE bootstrap_tenant_registry(): the bootstrap queries the
    TenantAPIKey model, which selects every mapped column. On an older database
    the first start otherwise failed with "no such column
    tenant_api_keys.sign_scopes" and seeded nothing (seen on P3, 11.11.2026).
    """
    cols = {row[1] for row in conn.execute(text("PRAGMA table_info(tenant_api_keys)"))}
    if not cols:
        return  # table is new: create_all already built it complete
    for name, ddl in _TENANT_KEY_COLUMNS:
        if name not in cols:
            conn.execute(text(f"ALTER TABLE tenant_api_keys ADD COLUMN {name} {ddl}"))
            print(f"✅ migration: added tenant_api_keys.{name}")
            if name == "publish_families" and "may_publish_to_post" in cols:
                # 6689/I2: carry the #3319 flag over once, when the new column
                # is born. may_publish_to_post itself stays untouched, so the
                # previous release still finds it after a rollback.
                n = conn.execute(text("UPDATE tenant_api_keys SET publish_families = 'content-post' "
                                      "WHERE may_publish_to_post = 1")).rowcount
                print(f"✅ migration: publish_families=content-post for {n} key(s) with may_publish_to_post")


async def connect_db():
    """Connect to database (for startup)"""
    await database.connect()
    try:
        create_tables()
    except OperationalError as exc:
        message = str(exc).lower()
        if "already exists" in message:
            print(f"Info: Ignoring table creation race condition during connect: {exc}")
        else:
            raise

    # Lightweight, idempotent migrations for SQLite deployments
    try:
        if settings.DATABASE_URL.startswith("sqlite"):
            with engine.connect() as conn:
                # Ensure storage_objects has AI analysis columns
                scols = {row[1] for row in conn.execute(text("PRAGMA table_info(storage_objects)"))}

                if "ai_category" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_category VARCHAR"))
                if "ai_danger_potential" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_danger_potential INTEGER"))

                # Ensure storage_objects has link_id column for linking related files
                if "link_id" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN link_id VARCHAR"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_storage_link_id ON storage_objects (link_id)"))

                # Ensure storage_objects has webview_url column for web-optimized images
                if "webview_url" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN webview_url VARCHAR"))

                # Ensure storage_objects has HLS transcoding columns
                if "hls_url" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN hls_url VARCHAR"))
                if "transcoding_status" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN transcoding_status VARCHAR"))
                if "transcoding_progress" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN transcoding_progress INTEGER"))
                if "transcoding_error" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN transcoding_error TEXT"))
                if "transcoded_file_size_bytes" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN transcoded_file_size_bytes INTEGER"))
                if "ai_safety_status" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_safety_status VARCHAR"))
                if "ai_safety_error" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_safety_error TEXT"))

                # Ensure storage_objects has multi-tenancy column
                if "tenant_id" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN tenant_id VARCHAR(50) DEFAULT 'arkturian'"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_storage_tenant ON storage_objects (tenant_id)"))

                # Ensure storage_objects has AI metadata fields (v2.0)
                if "ai_title" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_title VARCHAR(500)"))
                if "ai_subtitle" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_subtitle TEXT"))
                if "ai_tags" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_tags JSON"))
                if "ai_collections" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_collections JSON"))
                if "safety_info" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN safety_info JSON"))

                # Ensure storage_objects has storage mode fields (v3.0)
                if "storage_mode" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN storage_mode VARCHAR DEFAULT 'copy'"))
                if "reference_path" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN reference_path VARCHAR"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_storage_reference_path ON storage_objects (reference_path)"))
                if "external_uri" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN external_uri VARCHAR"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_storage_external_uri ON storage_objects (external_uri)"))
                if "ai_context_metadata" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN ai_context_metadata JSON"))

                # TTL: assets with expires_at get auto-purged by cleanup job
                if "expires_at" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN expires_at DATETIME"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_storage_expires_at ON storage_objects (expires_at)"))

                # OpenCloud reference objects (#2810)
                for _col, _ddl in (("opencloud_space_id", "VARCHAR"), ("opencloud_file_id", "VARCHAR"),
                                   ("reference_mtime_ns", "BIGINT"), ("reference_size", "BIGINT"),
                                   ("reference_state", "VARCHAR"), ("reference_changed_at", "DATETIME")):
                    if _col not in scols:
                        conn.execute(text(f"ALTER TABLE storage_objects ADD COLUMN {_col} {_ddl}"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_storage_objects_opencloud_file_id "
                                  "ON storage_objects (opencloud_file_id)"))
                # Trusted upstream (#6448). Only added: the previous release ignores them.
                for _col in ("upstream_name", "upstream_asset_id", "upstream_version"):
                    if _col not in scols:
                        conn.execute(text(f"ALTER TABLE storage_objects ADD COLUMN {_col} VARCHAR"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_storage_objects_upstream_asset_id "
                                  "ON storage_objects (upstream_asset_id)"))

                # Encrypted objects (#3230)
                for _col, _ddl in (("encrypted", "BOOLEAN NOT NULL DEFAULT 0"), ("enc_kid", "VARCHAR"),
                                   ("enc_wrapped_dek", "BLOB"), ("enc_recovery_kid", "VARCHAR"),
                                   ("enc_wrapped_dek_recovery", "BLOB"), ("enc_filename", "TEXT"),
                                   ("plain_size", "BIGINT")):
                    if _col not in scols:
                        conn.execute(text(f"ALTER TABLE storage_objects ADD COLUMN {_col} {_ddl}"))

                # Sichtbarkeitsstufen personal / intern (#3329)
                if "visibility_level" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN visibility_level VARCHAR(16)"))
                # Missbrauchsprüfung vor öffentlich/außen (#3329 c)
                if "abuse_status" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN abuse_status VARCHAR(16)"))
                if "public_pending" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN public_pending BOOLEAN NOT NULL DEFAULT 0"))
                # #3811: home tenant of the caller behind the MCP gateway
                if "origin_tenant" not in scols:
                    conn.execute(text("ALTER TABLE storage_objects ADD COLUMN origin_tenant VARCHAR(64)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_storage_objects_origin_tenant "
                                      "ON storage_objects (origin_tenant)"))

                conn.commit()
    except Exception as e:
        print(f"Warning: Database migration failed: {e}")
        # Do not fail startup on migration errors

    # Own try block: a failure above must not skip it, the bootstrap below needs it.
    try:
        if settings.DATABASE_URL.startswith("sqlite"):
            with engine.connect() as conn:
                migrate_tenant_api_keys(conn)
                conn.commit()
    except Exception as e:
        print(f"Warning: tenant_api_keys migration failed: {e}")

    try:
        from tenancy.config import bootstrap_tenant_registry

        bootstrap_tenant_registry()
    except Exception as exc:
        print(f"Warning: Tenant registry bootstrap failed: {exc}")

async def disconnect_db():
    """Disconnect from database (for shutdown)"""
    await database.disconnect()
