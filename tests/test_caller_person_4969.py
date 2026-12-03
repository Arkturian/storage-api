"""#4969: an upload of a person through the MCP gateway belongs to that person.

The gateway sends X-Caller-Person (e-mail of the verified human JWT). Only a
key flagged may_assert_scope (or the master key) is believed. The upload is
bound to cloud-user:<id> of an EXISTING principal; none is created, admin and
machine principals never count. With share_with the gateway adds the agent's
scope as grant_scope, so "ChatGPT, put it there for CloudV2" works.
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

GATEWAY = "k-gateway-4969"
ORIGIN = "k-origin-4969"
PLAIN = "k-plain-4969"
PERSON = "alex-4969@example.org"


class _Tor:
    async def verschluesseln_pflicht(self, inhaber):
        inhaber()  # the scopes must resolve, as in production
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
    for email, trust in (("system@api", "user"), ("plain@example.org", "user"), (PERSON, "user"),
                         ("chef-4969@example.org", "admin")):
        s.add(User(email=email, display_name="u", password_hash="", api_key=None, trust_level=trust, device_ids=[]))
    s.commit()
    s.add_all([
        TenantAPIKey(api_key=GATEWAY, tenant_id="arkturian", label="mcp-gateway", is_active=True,
                     acts_as_email="system@api", may_assert_scope=True),
        TenantAPIKey(api_key=ORIGIN, tenant_id="arkturian", label="portal", is_active=True,
                     acts_as_email="system@api", may_assert_origin=True),
        TenantAPIKey(api_key=PLAIN, tenant_id="arkturian", label="plain", is_active=True,
                     acts_as_email="plain@example.org"),
    ])
    s.commit()
    person_id = s.query(User).filter(User.email == PERSON).one().id
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    try:
        yield TestClient(main.app, raise_server_exceptions=False), eng, person_id
    finally:
        main.app.dependency_overrides.clear()


def _upload(c, key, headers=None, name="a.zip", **fields):
    data = {"context": "t", "private": "true", "reuse_existing": "false", "ai_mode": "none", **fields}
    return c.post("/storage/upload", headers={"X-API-KEY": key, **(headers or {})}, data=data,
                  files={"file": (name, b"payload-4969-" + name.encode(), "application/zip")})


def _grants(eng, oid):
    with eng.connect() as conn:
        return {r[0] for r in conn.execute(text("SELECT scope FROM media_grants WHERE object_id=:i"), {"i": oid})}


def _users(eng):
    with eng.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM users")).scalar()


def test_gateway_upload_of_a_person_is_bound_to_that_person(env):
    c, eng, pid = env
    r = _upload(c, GATEWAY, {"X-Caller-Person": PERSON.upper(), "X-Grant-Scope-Restrict": "mcp-gateway:ohne storage-scope"})
    assert r.status_code == 200, r.text
    assert _grants(eng, r.json()["id"]) == {f"cloud-user:{pid}"}
    assert r.json().get("grant_scope") == f"cloud-user:{pid}"


def test_share_with_binds_the_named_agent_too(env):
    c, eng, pid = env
    r = _upload(c, GATEWAY, {"X-Caller-Person": PERSON}, name="b.zip", grant_scope="cloud-session:CloudV2")
    assert r.status_code == 200, r.text
    assert _grants(eng, r.json()["id"]) == {f"cloud-user:{pid}", "cloud-session:CloudV2"}


def test_ticket_carries_the_person_into_the_put(env):
    c, eng, pid = env
    t = c.post("/storage/upload-ticket", headers={"X-API-KEY": GATEWAY, "X-Caller-Person": PERSON},
               params={"filename": "c.zip", "private": "true", "ai_mode": "none"})
    assert t.status_code == 200, t.text
    url = t.json()["upload_url"]
    path = url[url.index("/storage/"):]
    r = c.put(path, content=b"ticket-4969")
    assert r.status_code == 200, r.text
    assert _grants(eng, r.json()["id"]) == {f"cloud-user:{pid}"}


@pytest.mark.parametrize("key", [PLAIN, ORIGIN])
def test_header_from_another_key_binds_nothing(env, key):
    c, eng, _ = env
    r = _upload(c, key, {"X-Caller-Person": PERSON}, name=f"{key}.zip")
    assert r.status_code == 200, r.text
    assert _grants(eng, r.json()["id"]) == set()


@pytest.mark.parametrize("who", ["fremd-4969@example.org", "chef-4969@example.org", "system@api", "kein-at"])
def test_unknown_admin_or_machine_person_binds_nothing_and_creates_nobody(env, who):
    c, eng, _ = env
    before = _users(eng)
    r = _upload(c, GATEWAY, {"X-Caller-Person": who}, name="d.zip")
    assert r.status_code == 200, r.text
    assert _grants(eng, r.json()["id"]) == set()
    assert _users(eng) == before


def test_agent_upload_is_unchanged(env):
    c, eng, _ = env
    r = _upload(c, GATEWAY, name="e.zip", grant_scope="cloud-session:Blender")
    assert _grants(eng, r.json()["id"]) == {"cloud-session:Blender"}


def test_reading_stays_restricted_for_the_connector(env):
    c, eng, pid = env
    oid = _upload(c, GATEWAY, {"X-Caller-Person": PERSON}, name="f.zip").json()["id"]
    r = c.get(f"/storage/objects/{oid}", headers={"X-API-KEY": GATEWAY, "X-Caller-Person": PERSON,
                                                  "X-Grant-Scope-Restrict": "mcp-gateway:ohne storage-scope"})
    assert r.status_code == 404, r.text
