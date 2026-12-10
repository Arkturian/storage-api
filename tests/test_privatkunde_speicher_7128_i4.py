"""7128/I4 (Projekt 56 Neukunden Privat): the storage area of a private
customer stays his own behind the MCP gateway.

A private customer has a personal tenant (I2: user-<uuid12>); his assistant
uploads through the gateway, so the object belongs to system@api, carries
origin_tenant = his tenant and a binding grant to his assistant's scope.
Three holes closed here (Befund 7138, G9 and the storage-api section):

* A ?sig= with any value let a narrowed caller past the object gate on every
  route, DELETE and PATCH included (G9). Now only GET/HEAD of the media
  route, which verifies the signature itself.
* A share (assets_share, share:/share-ro:) let the recipient delete and
  overwrite. Now it opens reads only.
* An agent of the gateway's own tenant met no tenant wall and could change a
  customer's object once it was public or shared with it. Now changes to an
  object of another tenant need a caller of that tenant.

Plus the chunked upload: the scope is fixed by the first chunk (409
scope_changed), so a later chunk cannot bind plaintext to a private account.
Real REST path, no credentials.
"""
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402
from tests.test_privat_upload_6701_n1 import (  # noqa: E402,F401
    OPEN_KEY, PAYLOAD, PRIVATE_AGENT, _plaintext_on_disk, env as privat_env)

GATEWAY = "k-gateway-7128"
A, B, OP = "user-aaaaaaaaaaaa", "user-bbbbbbbbbbbb", "arkturian"

# name -> (origin_tenant, is_public, private_media, grants [(scope, via)])
ROWS = {
    "a_priv": (A, False, True, [("cloud-session:AssistA", "upload"),
                                ("cloud-session:OpAgent", "share-ro:cloud-session:AssistA")]),
    "a_pub": (A, True, False, [("cloud-session:AssistA", "upload")]),
    "op_priv": (None, False, True, [("cloud-session:OpOwner", "upload"),
                                    ("cloud-session:OpAgent", "share:cloud-session:OpOwner")]),
    # a share from before the prefixes (granted_via exactly "share", 30.10.)
    "op_old_share": (None, False, True, [("cloud-session:OpOwner", "upload"),
                                         ("cloud-session:OpAgent", "share")]),
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage.service import generic_storage

    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media").mkdir(parents=True)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    system = User(email="system@api", display_name="s", password_hash="", api_key=None, trust_level="user", device_ids=[])
    s.add(system)
    s.commit()
    s.add(TenantAPIKey(api_key=GATEWAY, tenant_id=OP, label="mcp-gateway", is_active=True,
                       acts_as_email="system@api", may_assert_scope=True))
    s.commit()
    ids = {}
    for i, (name, (origin, public, pm, grants)) in enumerate(ROWS.items()):
        o = StorageObject(object_key=f"k/{name}", original_filename=f"{name}.png", file_url=f"/u/{name}.png",
                          mime_type="image/png", file_size_bytes=10, checksum=f"c{i}", is_public=public,
                          owner_user_id=system.id, tenant_id=OP, context="t", link_id="i4",
                          metadata_json={"private_media": True} if pm else {}, origin_tenant=origin)
        s.add(o)
        s.flush()
        ids[name] = o.id
        for scope, via in grants:
            s.add(MediaGrant(object_id=o.id, scope=scope, granted_by_user_id=system.id, granted_via=via))
    s.commit()
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    try:
        yield TestClient(main.app, raise_server_exceptions=False), S, ids
    finally:
        main.app.dependency_overrides.clear()


def agent(name, tenant):
    return {"X-API-KEY": GATEWAY, "X-Grant-Scope-Restrict": f"cloud-session:{name}",
            "X-Caller-Tenant": tenant, "X-Grant-Scope-Tenants": tenant}


def exists(S, oid):
    s = S()
    try:
        return s.query(StorageObject).filter(StorageObject.id == oid).first() is not None
    finally:
        s.close()


# ── G9: a signature is no pass for changes or other routes ──────────────────

@pytest.mark.parametrize("method", ["delete", "patch"])
def test_foreign_customer_cannot_change_with_a_fake_signature(env, method):
    c, S, ids = env
    oid = ids["a_priv"]
    kw = {"json": {"title": "gekapert"}} if method == "patch" else {}
    r = getattr(c, method)(f"/storage/objects/{oid}?sig=x&exp=1&kid=k1", headers=agent("AssistB", B), **kw)
    assert r.status_code == 404, r.text
    assert exists(S, oid)


def test_foreign_customer_cannot_read_metadata_with_a_fake_signature(env):
    c, _S, ids = env
    r = c.get(f"/storage/objects/{ids['a_priv']}?sig=x", headers=agent("AssistB", B))
    assert r.status_code == 404, r.text


def test_media_route_still_checks_the_signature_itself(env):
    """The gate lets ?sig= through on the media route; that route answers 403
    for a wrong signature (a 404 here would mean the gate blocked a signed read)."""
    c, _S, ids = env
    r = c.get(f"/storage/media/{ids['a_priv']}?sig=x&exp=1&kid=k1", headers=agent("AssistB", B))
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "invalid_signature"


# ── Shares open reads only ───────────────────────────────────────────────────

def test_share_ro_recipient_reads_but_cannot_delete_a_customer_file(env):
    c, S, ids = env
    oid = ids["a_priv"]
    assert c.get(f"/storage/objects/{oid}", headers=agent("OpAgent", OP)).status_code == 200
    r = c.delete(f"/storage/objects/{oid}", headers=agent("OpAgent", OP))
    assert r.status_code == 404, r.text
    assert exists(S, oid)


def test_share_recipient_in_the_same_tenant_cannot_delete(env):
    """B1 on its own: no tenant wall involved, only the kind of grant."""
    c, S, ids = env
    oid = ids["op_priv"]
    assert c.get(f"/storage/objects/{oid}", headers=agent("OpAgent", OP)).status_code == 200
    r = c.delete(f"/storage/objects/{oid}", headers=agent("OpAgent", OP))
    assert r.status_code == 404, r.text
    assert exists(S, oid)


# ── The wall holds both ways ─────────────────────────────────────────────────

def test_operator_agent_cannot_change_a_public_customer_file(env):
    c, S, ids = env
    oid = ids["a_pub"]
    assert c.get(f"/storage/objects/{oid}", headers=agent("OpAgent", OP)).status_code == 200  # public: readable
    r = c.patch(f"/storage/objects/{oid}", headers=agent("OpAgent", OP), json={"title": "gekapert"})
    assert r.status_code == 404, r.text
    r = c.delete(f"/storage/objects/{oid}", headers=agent("OpAgent", OP))
    assert r.status_code == 404, r.text
    assert exists(S, oid)


def test_foreign_customer_is_refused_on_every_way(env):
    c, S, ids = env
    oid = ids["a_priv"]
    h = agent("AssistB", B)
    assert c.get(f"/storage/objects/{oid}", headers=h).status_code == 404
    assert c.get(f"/storage/media/{oid}", headers=h).status_code in (403, 404)
    assert c.patch(f"/storage/objects/{oid}", headers=h, json={"title": "x"}).status_code == 404
    assert c.delete(f"/storage/objects/{oid}", headers=h).status_code == 404
    assert exists(S, oid)


# ── The owner keeps every way ────────────────────────────────────────────────

def test_owner_reads_changes_and_deletes_his_own_file(env):
    c, S, ids = env
    oid = ids["a_priv"]
    h = agent("AssistA", A)
    assert c.get(f"/storage/objects/{oid}", headers=h).status_code == 200
    r = c.patch(f"/storage/objects/{oid}", headers=h, json={"title": "Befund"})
    assert r.status_code == 200, r.text
    assert c.delete(f"/storage/objects/{oid}", headers=h).status_code == 200
    assert not exists(S, oid)


def test_operator_owner_keeps_its_own_upload(env):
    c, S, ids = env
    oid = ids["op_priv"]
    assert c.delete(f"/storage/objects/{oid}", headers=agent("OpOwner", OP)).status_code == 200
    assert not exists(S, oid)


# ── Chunked upload: the first chunk fixes the scope ──────────────────────────

def test_chunk_scope_cannot_switch_to_a_private_account(privat_env):
    body = base64.b64encode(PAYLOAD).decode()
    half = len(body) // 2
    params = {"upload_id": "u-7128", "total_chunks": 2, "filename": "tagebuch.txt"}
    h = {"X-API-KEY": OPEN_KEY}
    r = privat_env.c.post("/storage/upload-chunk", headers=h, content=body[:half],
                          params={**params, "index": 0, "grant_scope": "cloud-session:OffenAgent"})
    assert r.status_code == 200 and r.json()["complete"] is False, r.text
    r = privat_env.c.post("/storage/upload-chunk", headers=h, content=body[half:],
                          params={**params, "index": 1, "grant_scope": f"cloud-session:{PRIVATE_AGENT}"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "scope_changed"
    assert not _plaintext_on_disk(privat_env)


def test_chunk_with_the_same_scope_still_completes(privat_env):
    body = base64.b64encode(PAYLOAD).decode()
    half = len(body) // 2
    params = {"upload_id": "u-7128b", "total_chunks": 2, "filename": "tagebuch.txt",
              "grant_scope": f"cloud-session:{PRIVATE_AGENT}"}
    h = {"X-API-KEY": OPEN_KEY}
    assert privat_env.c.post("/storage/upload-chunk", headers=h, content=body[:half],
                             params={**params, "index": 0}).status_code == 200
    r = privat_env.c.post("/storage/upload-chunk", headers=h, content=body[half:], params={**params, "index": 1})
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True


def test_old_unprefixed_share_opens_reads_only(env):
    c, S, ids = env
    oid = ids["op_old_share"]
    assert c.get(f"/storage/objects/{oid}", headers=agent("OpAgent", OP)).status_code == 200
    assert c.delete(f"/storage/objects/{oid}", headers=agent("OpAgent", OP)).status_code == 404
    assert exists(S, oid)
