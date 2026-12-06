"""#5269 (Alex 06.12.2026): sharing an encrypted file in a chat is the release
for the channel's members.

The owner's own encrypted upload (cloud-user:<n>, bound via `upload`) may be
published to exactly one chat:<kanal> by the chat-signer key, and the
chat-signer then signs it there. Nothing else changes: no other target kind,
no agent source, no received file, no other key, no binding planted outside
the publish step. All calls go through the real REST routes, without real
credentials. Gegenprobe: the positive tests are red on 496d0a2.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageDecryptLog, StorageObject, TenantAPIKey, User  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

CHAT_KEY = "k-chat-5269"
POST_KEY = "k-post-5269"
CLOUD_KEY = "k-cloud-5269"      # signs every scope of the tenant, no may_sign_encrypted
PERSON = "cloud-user:7"
OTHER_PERSON = "cloud-user:8"
AGENT = "cloud-session:CloudV2"
CHANNEL = "chat:k-5269"
CHANNEL_2 = "chat:k-5270"


def _key(**cols):
    return TenantAPIKey(**{k: v for k, v in cols.items() if hasattr(TenantAPIKey, k)})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", '{"k1": "' + "x" * 40 + '"}')
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    monkeypatch.delenv("STORAGE_EVENTS_REDIS_URL", raising=False)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng, tables=[StorageObject.__table__, MediaGrant.__table__, TenantAPIKey.__table__,
                                                 User.__table__, StorageDecryptLog.__table__])
    S = sessionmaker(bind=eng)
    s = S()
    for uid in (7, 8):
        s.add(User(id=uid, email=f"m{uid}@example.org", display_name="m", password_hash="", api_key=f"k-user-{uid}",
                   trust_level="user", device_ids=[]))
    s.add_all([
        _key(api_key=CHAT_KEY, tenant_id="arkturian", label="content-api chat", is_active=True,
             sign_tenants="arkturian", sign_scopes="chat:*", publish_families="chat", route_profile="chat-signer"),
        _key(api_key=POST_KEY, tenant_id="arkturian", label="content", is_active=True,
             sign_tenants="arkturian", publish_families="content-post"),
        _key(api_key=CLOUD_KEY, tenant_id="arkturian", label="cloud", is_active=True, sign_tenants="arkturian"),
    ])
    names = ("enc", "enc_agent", "enc_received", "enc_planted", "enc_published", "plain")
    objs = {k: StorageObject(object_key=k, tenant_id="arkturian", encrypted=(k != "plain"), is_public=False,
                             owner_user_id=1, metadata_json={"private_media": True},
                             original_filename=f"{k}.pdf", mime_type="application/pdf", file_size_bytes=10)
            for k in names}
    s.add_all(objs.values()); s.commit()
    for k, scope, via in (("enc", PERSON, "upload"), ("enc_agent", AGENT, "upload"),
                          ("enc_received", OTHER_PERSON, "upload"), ("enc_received", PERSON, "share-ro:" + OTHER_PERSON),
                          ("enc_planted", PERSON, "upload"), ("enc_planted", CHANNEL, "upload"),
                          ("enc_published", PERSON, "upload"), ("enc_published", CHANNEL, "share-ro:" + PERSON),
                          ("plain", PERSON, "upload")):
        s.add(MediaGrant(object_id=objs[k].id, scope=scope, granted_by_user_id=1, granted_via=via))
    s.commit()
    ids = {k: o.id for k, o in objs.items()}
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    main.app.dependency_overrides[storage_routes.get_current_user] = lambda: SimpleNamespace(id=99)
    try:
        yield SimpleNamespace(c=TestClient(main.app), S=S, ids=ids)
    finally:
        main.app.dependency_overrides.clear()


def _code(r):
    d = r.json().get("detail")
    return d.get("code") if isinstance(d, dict) else d


def _publish(env, obj, src=PERSON, dst=CHANNEL, key=CHAT_KEY):
    return env.c.post("/storage/grants/share", headers={"X-API-KEY": key},
                      json={"tenant": "arkturian", "object_id": env.ids[obj], "from_scope": src, "to_scopes": [dst]})


def _sign(env, obj, scope=CHANNEL, key=CHAT_KEY, ttl=900):
    r = env.c.post("/storage/sign", headers={"X-API-KEY": key},
                   json={"tenant": "arkturian", "scope": scope, "ids": [env.ids[obj]], "ttl": ttl})
    return r, (r.json().get("items") or [{}])[0] if r.status_code == 200 else {}


def _via(env, obj):
    s = env.S()
    try:
        return {g.scope: g.granted_via for g in s.query(MediaGrant).filter_by(object_id=env.ids[obj])}
    finally:
        s.close()


# --- the release ---------------------------------------------------------------------------

def test_owner_shares_her_encrypted_upload_into_a_channel(env):
    r = _publish(env, "enc")
    assert r.status_code == 200, r.text
    assert r.json()["shared"] == [CHANNEL]
    assert _via(env, "enc")[CHANNEL] == "share-ro:" + PERSON


def test_chat_signer_signs_it_for_the_channel_capped_at_five_minutes(env):
    assert _publish(env, "enc").status_code == 200
    r, item = _sign(env, "enc")
    assert r.status_code == 200 and item.get("signed") is True, item
    assert item.get("encrypted") is True and item.get("ttl") == 300


def test_signing_leaves_the_audit_row(env):
    assert _publish(env, "enc").status_code == 200
    _sign(env, "enc")
    s = env.S()
    try:
        rows = s.query(StorageDecryptLog).filter_by(object_id=env.ids["enc"], via="sign").all()
    finally:
        s.close()
    assert [x.principal for x in rows] == ["sign:content-api chat|" + CHANNEL]


def test_sign_side_alone_opens_a_published_binding(env):
    # The binding as the publish step leaves it; isolates the /sign change.
    r, item = _sign(env, "enc_published")
    assert r.status_code == 200 and item.get("signed") is True and item.get("encrypted") is True, item


# --- what stays closed -----------------------------------------------------------------------

def test_other_channel_is_not_signed(env):
    assert _publish(env, "enc").status_code == 200
    r, item = _sign(env, "enc", scope=CHANNEL_2)
    assert r.status_code == 200 and item.get("error") == "not_granted"


@pytest.mark.parametrize("obj,src", [
    ("enc_agent", AGENT),           # an agent's upload: Alex released the owner's sharing only
    ("enc_received", PERSON),       # shared with her, not her own upload
])
def test_encrypted_from_another_source_is_refused(env, obj, src):
    before = _via(env, obj)
    r = _publish(env, obj, src=src)
    assert r.status_code == 403 and _code(r) == "encrypted_publish_not_allowed"
    assert _via(env, obj) == before


def test_encrypted_to_a_post_is_still_refused(env):
    # content-post takes agents' own files (#3319); an encrypted one stays refused.
    r = _publish(env, "enc_agent", src=AGENT, dst="content-post:1", key=POST_KEY)
    assert r.status_code == 403 and _code(r) == "encrypted_publish_not_allowed"
    assert "content-post:1" not in _via(env, "enc_agent")


def test_chat_binding_outside_the_publish_step_is_not_signed(env):
    # A chat binding that did not come from the owner's publish step (planted
    # by hand or an old path) must not open the file.
    r, item = _sign(env, "enc_planted")
    assert r.status_code == 200 and item.get("error") == "encrypted_sign_not_allowed"


def test_no_other_key_signs_the_channel(env):
    assert _publish(env, "enc").status_code == 200
    r, _ = _sign(env, "enc", key=CLOUD_KEY)
    assert r.status_code == 403 and _code(r) == "scope_reserved"


def test_plain_file_publish_is_unchanged(env):
    assert _publish(env, "plain").status_code == 200
    r, item = _sign(env, "plain")
    assert item.get("signed") is True and "encrypted" not in item
