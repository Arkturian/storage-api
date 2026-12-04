"""6924/I5: no key may drop a file into a stranger's list or onto a post.

- cloud-user:<n> at upload: only the person themself, the portal of the
  cloud-api (may_assert_origin), the gateway (may_assert_scope) or the master.
- content-post: at upload: never; a post gets files only through the publish
  step (/grants/share, #3319). chat: was reserved already (6689/I2).
- /fetch owner_email: the same gate as /upload (#1960), not trust_level alone.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import TenantAPIKey, User  # noqa: E402

SERVICE = "k-service-i5"     # acts as system@api, no flags (knowledge-api, transcoding ...)
PORTAL = "k-portal-i5"       # cloud-api portal: may_assert_origin
GATEWAY = "k-gateway-i5"     # MCP gateway: may_assert_scope
OWNER = "k-owner-i5"         # may_set_owner
PERSON_KEY = "k-person-i5"   # a person's own key


class _Tor:
    async def verschluesseln_pflicht(self, inhaber):
        inhaber()
        return False


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage import privat
    from storage.service import generic_storage

    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media").mkdir(parents=True)
    monkeypatch.setattr(privat, "tor", lambda: _Tor())
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add(User(email="system@api", display_name="s", password_hash="", api_key=None, trust_level="admin", device_ids=[]))
    s.add(User(email="person-i5@example.org", display_name="p", password_hash="", api_key=PERSON_KEY,
               trust_level="user", device_ids=[]))
    s.add(User(email="opfer-i5@example.org", display_name="o", password_hash="", api_key=None,
               trust_level="user", device_ids=[]))
    s.commit()
    s.add_all([
        TenantAPIKey(api_key=SERVICE, tenant_id="arkturian", label="service", is_active=True, acts_as_email="system@api"),
        TenantAPIKey(api_key=PORTAL, tenant_id="arkturian", label="portal", is_active=True, acts_as_email="system@api",
                     may_assert_origin=True),
        TenantAPIKey(api_key=GATEWAY, tenant_id="arkturian", label="mcp-gateway", is_active=True,
                     acts_as_email="system@api", may_assert_scope=True),
        TenantAPIKey(api_key=OWNER, tenant_id="arkturian", label="owner", is_active=True, acts_as_email="system@api",
                     may_set_owner=True),
    ])
    s.commit()
    ids = {u.email: u.id for u in s.query(User).all()}
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    try:
        yield TestClient(main.app, raise_server_exceptions=False), eng, ids
    finally:
        main.app.dependency_overrides.clear()


def _upload(c, key, scope, name="a.txt"):
    return c.post("/storage/upload", headers={"X-API-KEY": key},
                  data={"context": "t", "private": "true", "reuse_existing": "false", "ai_mode": "none",
                        "grant_scope": scope},
                  files={"file": (name, b"i5-" + name.encode(), "text/plain")})


def _code(r):
    d = r.json().get("detail")
    return d.get("code") if isinstance(d, dict) else d


def _objects(eng):
    with eng.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM storage_objects")).scalar()


def test_plain_service_key_may_not_bind_a_stranger(env):
    c, eng, ids = env
    r = _upload(c, SERVICE, f"cloud-user:{ids['opfer-i5@example.org']}")
    assert r.status_code == 403, r.text
    assert _code(r) == "scope_not_allowed"
    assert _objects(eng) == 0  # refused before anything is stored


def test_ticket_refuses_a_stranger_too(env):
    c, _, ids = env
    r = c.post("/storage/upload-ticket", headers={"X-API-KEY": SERVICE},
               params={"filename": "t.txt", "grant_scope": f"cloud-user:{ids['opfer-i5@example.org']}"})
    assert r.status_code == 403 and _code(r) == "scope_not_allowed"


@pytest.mark.parametrize("key", [PORTAL, GATEWAY])
def test_portal_and_gateway_may_bind_a_person(env, key):
    c, _, ids = env
    r = _upload(c, key, f"cloud-user:{ids['opfer-i5@example.org']}", name=f"{key}.txt")
    assert r.status_code == 200, r.text


def test_a_person_binds_their_own_scope(env):
    c, _, ids = env
    r = _upload(c, PERSON_KEY, f"cloud-user:{ids['person-i5@example.org']}")
    assert r.status_code == 200, r.text


def test_agent_scopes_are_unchanged(env):
    c, _, _ = env
    assert _upload(c, SERVICE, "cloud-session:GoogleFoto").status_code == 200


@pytest.mark.parametrize("scope", ["content-post:6924", "chat:kanal-1"])
def test_posts_and_channels_are_never_bound_at_upload(env, scope):
    c, eng, _ = env
    r = _upload(c, GATEWAY, scope)
    assert r.status_code == 403 and _code(r) == "scope_reserved"
    assert _objects(eng) == 0


def test_fetch_owner_email_needs_the_owner_flag(env):
    c, eng, _ = env
    before = _objects(eng)
    r = c.post("/storage/fetch", headers={"X-API-KEY": SERVICE},
               json={"url": "https://example.org/x.png", "owner_email": "neu-i5@example.org"})
    assert r.status_code == 403, r.text
    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM users WHERE email='neu-i5@example.org'")).scalar() == 0
    assert _objects(eng) == before
