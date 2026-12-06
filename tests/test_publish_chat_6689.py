"""6689/I2: file rights for chat channels.

content-api holds the one chat-signer key (sign_scopes chat:*, publish_families
chat). It has checked the sender's identity and channel membership, then
publishes the sender's own file to exactly one chat:<kanal-id>, unbinds it when
a message goes and drops the whole scope when a channel goes. chat: is
reserved: every other key gets 403, also one that is not narrowed at all.
All calls go through the real REST routes, without real credentials.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

CHAT_KEY = "k-chat-6689"
CLOUD_KEY = "k-cloud-6689"          # cloud-api: signs every scope of the tenant, not narrowed
POST_KEY = "k-post-6689"            # content-api today: publishes to posts only
ROGUE_KEY = "k-rogue-6689"          # publish_families=chat, but not the chat-signer profile
OTHER_TENANT_CHAT = "k-chat-oneal-6689"
PERSON = "cloud-user:7"
AGENT = "cloud-session:CloudV2"
OTHER = "cloud-session:Business"
CHANNEL = "chat:k-42"
CHANNEL_2 = "chat:k-43"


def _key(**cols):
    """A key row; columns the model does not know are left out, so the same
    tests also run against the commit before 6689/I2 (Gegenprobe)."""
    return TenantAPIKey(**{k: v for k, v in cols.items() if hasattr(TenantAPIKey, k)})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", '{"k1": "' + "x" * 40 + '"}')
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng, tables=[StorageObject.__table__, MediaGrant.__table__, TenantAPIKey.__table__,
                                                 User.__table__])
    S = sessionmaker(bind=eng)
    s = S()
    s.add(User(id=7, email="mensch@example.org", display_name="m", password_hash="", api_key="k-user-7",
               trust_level="user", device_ids=[]))
    s.add_all([
        _key(api_key=CHAT_KEY, tenant_id="arkturian", label="content-api chat", is_active=True,
                     sign_tenants="arkturian", sign_scopes="chat:*", publish_families="chat",
                     route_profile="chat-signer"),
        _key(api_key=CLOUD_KEY, tenant_id="arkturian", label="cloud", is_active=True,
                     sign_tenants="arkturian"),
        _key(api_key=POST_KEY, tenant_id="arkturian", label="content", is_active=True,
                     sign_tenants="arkturian", publish_families="content-post"),
        _key(api_key=ROGUE_KEY, tenant_id="arkturian", label="rogue", is_active=True,
                     sign_tenants="arkturian", publish_families="chat,content-post"),
        _key(api_key=OTHER_TENANT_CHAT, tenant_id="oneal", label="oneal chat", is_active=True,
                     sign_tenants="oneal", sign_scopes="chat:*", publish_families="chat",
                     route_profile="chat-signer"),
    ])
    objs = {k: StorageObject(object_key=k, tenant_id=t, encrypted=(k == "enc"), is_public=False,
                             owner_user_id=1, metadata_json={"private_media": True},
                             original_filename=f"{k}.pdf", mime_type="application/pdf", file_size_bytes=1234)
            for k, t in (("person", "arkturian"), ("agent", "arkturian"), ("received", "arkturian"),
                         ("enc", "arkturian"), ("stranger", "arkturian"), ("foreign", "oneal"),
                         ("person2", "arkturian"))}
    s.add_all(objs.values()); s.commit()
    for k, scope, via in (("person", PERSON, "upload"), ("agent", AGENT, "upload"),
                          ("received", OTHER, "upload"), ("received", PERSON, "share:" + OTHER),
                          ("enc", PERSON, "upload"), ("stranger", OTHER, "upload"),
                          ("foreign", PERSON, "upload"), ("person2", PERSON, "upload")):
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


def _post(env, path, body, key=CHAT_KEY, headers=None):
    return env.c.post(path, headers={"X-API-KEY": key, **(headers or {})}, json=body)


def _publish(env, obj, src=PERSON, dst=(CHANNEL,), key=CHAT_KEY, tenant="arkturian"):
    return _post(env, "/storage/grants/share",
                 {"tenant": tenant, "object_id": env.ids[obj], "from_scope": src, "to_scopes": list(dst)}, key=key)


def _via(env, obj):
    s = env.S()
    try:
        return {g.scope: g.granted_via for g in s.query(MediaGrant).filter_by(object_id=env.ids[obj])}
    finally:
        s.close()


def _sign(env, obj, scope=CHANNEL, key=CHAT_KEY):
    return _post(env, "/storage/sign", {"tenant": "arkturian", "scope": scope, "ids": [env.ids[obj]], "ttl": 300},
                 key=key)


def _code(r):
    return r.json()["detail"]["code"]


# --- the publish step ------------------------------------------------------------

@pytest.mark.parametrize("obj,src", [("person", PERSON), ("agent", AGENT)])
def test_own_file_is_published_to_one_channel_read_only(env, obj, src):
    r = _publish(env, obj, src=src)
    assert r.status_code == 200 and r.json()["shared"] == [CHANNEL]
    assert _via(env, obj)[CHANNEL] == "share-ro:" + src
    again = _publish(env, obj, src=src)
    assert again.status_code == 200 and again.json()["already"] == [CHANNEL]


def test_publish_answers_with_the_file_the_channel_shows(env):
    r = _publish(env, "person")
    assert r.json()["file"] == {"filename": "person.pdf", "mime_type": "application/pdf", "size_bytes": 1234}


def test_person_is_named_by_e_mail_and_resolved_here(env):
    r = _post(env, "/storage/grants/share", {"tenant": "arkturian", "object_id": env.ids["person"],
                                              "from_person": " Mensch@Example.org ", "to_scopes": [CHANNEL]})
    assert r.status_code == 200 and r.json()["from_scope"] == PERSON and r.json()["shared"] == [CHANNEL]
    assert _via(env, "person")[CHANNEL] == "share-ro:" + PERSON


def test_unknown_person_is_the_same_403_as_an_unbound_one(env):
    r = _post(env, "/storage/grants/share", {"tenant": "arkturian", "object_id": env.ids["person"],
                                              "from_person": "niemand@example.org", "to_scopes": [CHANNEL]})
    assert r.status_code == 403 and _code(r) == "not_granted"
    assert CHANNEL not in _via(env, "person")


@pytest.mark.parametrize("body,key", [
    ({"from_person": "mensch@example.org", "from_scope": PERSON, "to_scopes": [CHANNEL]}, CHAT_KEY),
    ({"to_scopes": [CHANNEL]}, CHAT_KEY),
    ({"from_person": "mensch@example.org", "to_scopes": [OTHER]}, CLOUD_KEY),   # only for the publish step
])
def test_source_must_be_named_exactly_once_and_person_only_for_publish(env, body, key):
    r = _post(env, "/storage/grants/share", {"tenant": "arkturian", "object_id": env.ids["person"], **body}, key=key)
    assert r.status_code == 422 and _code(r) == "invalid_source"
    assert set(_via(env, "person")) == {PERSON}


def test_channel_member_reads_it_through_the_chat_signer(env):
    assert _publish(env, "person").status_code == 200
    r = _sign(env, "person")
    assert r.status_code == 200
    item = r.json()["items"][0]
    assert item["signed"] is True and "sig=" in item["url"]


def test_unpublished_file_is_not_signed_for_the_channel(env):
    r = _sign(env, "person2")
    assert r.status_code == 200 and r.json()["items"][0]["error"] == "not_granted"


def test_foreign_storage_id_is_refused_and_nothing_bound(env):
    # Confused deputy: the sender names a file it cannot read.
    r = _publish(env, "stranger", src=PERSON)
    assert r.status_code == 403 and _code(r) == "not_granted"
    assert CHANNEL not in _via(env, "stranger")


def test_received_file_is_not_own(env):
    r = _publish(env, "received", src=PERSON)
    assert r.status_code == 403 and _code(r) == "not_own_file"
    assert CHANNEL not in _via(env, "received")


def test_encrypted_file_of_an_agent_is_refused(env):
    # #5269: only a person's own encrypted upload may go into a channel
    # (tests/test_encrypted_chat_5269.py); an agent's stays refused.
    s = env.S()
    try:
        s.add(MediaGrant(object_id=env.ids["enc"], scope=AGENT, granted_by_user_id=1, granted_via="upload"))
        s.commit()
    finally:
        s.close()
    r = _publish(env, "enc", src=AGENT)
    assert r.status_code == 403 and _code(r) == "encrypted_publish_not_allowed"
    assert CHANNEL not in _via(env, "enc")


def test_object_of_another_tenant_is_404(env):
    assert _publish(env, "foreign").status_code == 404
    assert CHANNEL not in _via(env, "foreign")


@pytest.mark.parametrize("src,dst", [
    (PERSON, (CHANNEL, CHANNEL_2)),          # exactly one target
    (PERSON, (OTHER,)),                      # chat-signer shares nothing else
    (CHANNEL, (CHANNEL_2,)),                 # a channel never passes a file on
    ("comm-message:1", (CHANNEL,)),          # not a person or agent
])
def test_chat_signer_does_nothing_but_the_publish_step(env, src, dst):
    r = _publish(env, "person", src=src, dst=dst)
    assert r.status_code == 403
    assert not any(s.startswith("chat:") for s in _via(env, "person"))


@pytest.mark.parametrize("key", [CLOUD_KEY, POST_KEY, ROGUE_KEY])
def test_no_other_key_publishes_to_a_channel(env, key):
    r = _publish(env, "person", key=key)
    assert r.status_code == 403
    assert CHANNEL not in _via(env, "person")


def test_chat_signer_of_another_tenant_cannot_publish_here(env):
    r = _publish(env, "person", key=OTHER_TENANT_CHAT)
    assert r.status_code == 403 and _code(r) == "sign_not_allowed"


def test_on_behalf_of_is_refused(env):
    r = env.c.post("/storage/grants/share", headers={"X-API-KEY": CHAT_KEY, "X-On-Behalf-Of": "a@b.c"},
                   json={"tenant": "arkturian", "object_id": env.ids["person"], "from_scope": PERSON,
                         "to_scopes": [CHANNEL]})
    assert r.status_code == 400


# --- chat: is reserved --------------------------------------------------------------

@pytest.mark.parametrize("key", [CLOUD_KEY, POST_KEY, ROGUE_KEY])
def test_only_the_chat_signer_signs_chat_scopes(env, key):
    assert _publish(env, "person").status_code == 200
    r = _sign(env, "person", key=key)
    assert r.status_code == 403 and _code(r) == "scope_reserved"


def test_chat_signer_signs_nothing_outside_chat(env):
    r = _sign(env, "person", scope=PERSON)
    assert r.status_code == 403 and _code(r) == "scope_not_allowed"


def test_cloud_key_still_signs_its_own_scopes(env):
    r = _sign(env, "person", scope=PERSON, key=CLOUD_KEY)
    assert r.status_code == 200 and r.json()["items"][0]["signed"] is True


@pytest.mark.parametrize("body", [
    {"from_scope": CHANNEL, "to_scope": CHANNEL_2},
    {"from_scope": PERSON, "to_scope": "chat:k-1"},
])
def test_chat_bindings_are_never_moved(env, body):
    r = _post(env, "/storage/grants/move", {"tenant": "arkturian", **body}, key=CLOUD_KEY)
    assert r.status_code in (403, 422)
    if body["from_scope"] == CHANNEL:
        assert _code(r) == "scope_reserved"


def test_lookup_of_a_chat_scope_is_reserved(env):
    r = _post(env, "/storage/grants/lookup", {"tenant": "arkturian", "scope": CHANNEL,
                                               "object_ids": [env.ids["person"]]}, key=CLOUD_KEY)
    assert r.status_code == 403 and _code(r) == "scope_reserved"


def test_upload_cannot_bind_a_chat_scope():
    with pytest.raises(HTTPException) as exc:
        storage_routes._check_upload_scope(f"{PERSON},{CHANNEL}")
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "scope_reserved"
    assert storage_routes._check_upload_scope(PERSON) == PERSON


# --- unbinding one message, dropping a channel ---------------------------------------

def test_deleting_a_message_unbinds_its_attachment(env):
    assert _publish(env, "person").status_code == 200
    r = _post(env, "/storage/grants/unshare", {"tenant": "arkturian", "object_id": env.ids["person"],
                                                "from_scope": PERSON, "scopes": [CHANNEL]})
    assert r.status_code == 200 and r.json()["revoked"] == [CHANNEL]
    assert CHANNEL not in _via(env, "person") and PERSON in _via(env, "person")  # the file stays with its owner


def test_unshare_outside_chat_is_refused_for_the_chat_signer(env):
    r = _post(env, "/storage/grants/unshare", {"tenant": "arkturian", "object_id": env.ids["received"],
                                                "from_scope": OTHER, "scopes": [PERSON]})
    assert r.status_code == 403 and _code(r) == "grant_management_not_allowed"
    assert PERSON in _via(env, "received")


def test_other_keys_cannot_unbind_chat(env):
    assert _publish(env, "person").status_code == 200
    r = _post(env, "/storage/grants/unshare", {"tenant": "arkturian", "object_id": env.ids["person"],
                                                "from_scope": PERSON, "scopes": [CHANNEL]}, key=CLOUD_KEY)
    assert r.status_code == 403 and _code(r) == "scope_reserved"
    assert CHANNEL in _via(env, "person")


def test_deleting_a_channel_drops_all_its_bindings(env):
    assert _publish(env, "person").status_code == 200
    assert _publish(env, "agent", src=AGENT).status_code == 200
    assert _publish(env, "person2", dst=(CHANNEL_2,)).status_code == 200
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": CHANNEL})
    assert r.status_code == 200 and r.json() == {"scope": CHANNEL, "dropped": 2}
    assert CHANNEL not in _via(env, "person") and CHANNEL not in _via(env, "agent")
    assert PERSON in _via(env, "person") and AGENT in _via(env, "agent")
    assert CHANNEL_2 in _via(env, "person2")  # another channel keeps its file


def test_drop_touches_only_objects_of_the_named_tenant(env):
    s = env.S()
    s.add(MediaGrant(object_id=env.ids["foreign"], scope=CHANNEL, granted_by_user_id=1, granted_via="test"))
    s.commit(); s.close()
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": CHANNEL})
    assert r.status_code == 200
    assert CHANNEL in _via(env, "foreign")


@pytest.mark.parametrize("key,scope,status,code", [
    (CLOUD_KEY, CHANNEL, 403, "scope_reserved"),             # reserved for the chat-signer
    (ROGUE_KEY, CHANNEL, 403, "scope_reserved"),
    (CHAT_KEY, PERSON, 403, "grant_management_not_allowed"),  # chat-signer drops only chat:
    (OTHER_TENANT_CHAT, CHANNEL, 403, "sign_not_allowed"),    # not this tenant's key
    ("k-no-such-key", CHANNEL, 403, "sign_not_allowed"),      # no tenant key at all
])
def test_drop_is_refused_without_the_right(env, key, scope, status, code):
    assert _publish(env, "person").status_code == 200
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": scope}, key=key)
    assert r.status_code == status and _code(r) == code
    assert CHANNEL in _via(env, "person") and PERSON in _via(env, "person")


def test_drop_refuses_on_behalf_of(env):
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": CHANNEL},
              headers={"X-On-Behalf-Of": "a@b.c"})
    assert r.status_code == 400


def test_unnarrowed_key_drops_a_plain_scope_of_its_tenant(env):
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": OTHER}, key=CLOUD_KEY)
    assert r.status_code == 200 and r.json()["dropped"] == 2  # received + stranger
    assert OTHER not in _via(env, "stranger")


# --- sign-scope grammar ---------------------------------------------------------------

@pytest.mark.parametrize("entry,scope,hit", [
    ("chat:*", "chat:k-1", True),
    ("chat:*", "chatroom:k-1", False),
    ("chat:*", "cloud-user:7", False),
    ("chat:k-1", "chat:k-1", True),
    ("chat:k-1", "chat:k-2", False),
    ("chat*", "chat:k-1", False),        # malformed wildcard matches nothing
    ("*", "chat:k-1", False),
    ("*:*", "chat:k-1", False),
    ("chat:k-*", "chat:k-1", False),
])
def test_sign_scope_grammar(entry, scope, hit):
    from storage import scope_rules
    assert scope_rules.sign_scope_matches(scope, [entry]) is hit


# --- migration ------------------------------------------------------------------------

def test_migration_carries_the_post_flag_over_once(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path/'old.db'}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE tenant_api_keys (api_key VARCHAR PRIMARY KEY, tenant_id VARCHAR, "
                          "label VARCHAR, is_active BOOLEAN, created_at DATETIME, last_used_at DATETIME, "
                          "may_publish_to_post BOOLEAN DEFAULT 0)"))
        conn.execute(text("INSERT INTO tenant_api_keys (api_key, tenant_id, is_active, may_publish_to_post) "
                          "VALUES ('content', 'arkturian', 1, 1), ('cloud', 'arkturian', 1, 0)"))
        database.migrate_tenant_api_keys(conn)
        rows = dict(conn.execute(text("SELECT api_key, publish_families FROM tenant_api_keys")).all())
        assert rows == {"content": "content-post", "cloud": None}
        # The old column stays for the previous release (rollback).
        assert conn.execute(text("SELECT may_publish_to_post FROM tenant_api_keys WHERE api_key='content'")).scalar() == 1
        # A later run does not undo an operator's decision.
        conn.execute(text("UPDATE tenant_api_keys SET publish_families = NULL WHERE api_key='content'"))
        database.migrate_tenant_api_keys(conn)
        assert conn.execute(text("SELECT publish_families FROM tenant_api_keys WHERE api_key='content'")).scalar() is None
