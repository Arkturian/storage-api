"""6725/I2: file rights for task attachments, the delta on top of 6689/I2.

project-api holds a project-uploader key with sign_scopes
"project-api:canvas,aufgabe:*" and publish_families "aufgabe". It publishes a
person's or an agent's own file to exactly one aufgabe:<id>, signs exactly
those files (own_only lifted only there), unbinds and drops them. own_only
stays on project-api:canvas. aufgabe: is reserved for project-uploader; a
project-uploader key without aufgabe:* (story-api) does not reach it either.
All calls go through the real REST routes, without real credentials.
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
from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

PROJECT = "k-project-6725"         # project-api: canvas + task attachments
STORY = "k-story-6725"             # story-api: project-uploader without aufgabe:*
CLOUD = "k-cloud-6725"             # cloud-api: signs every scope of the tenant
CHAT = "k-chat-6725"               # content-api chat-signer
CANVAS = "project-api:canvas"
PERSON = "cloud-user:7"
AGENT = "cloud-session:Projektleitung"
OTHER = "cloud-session:Business"
TASK = "aufgabe:t-1"
TASK_2 = "aufgabe:t-2"


def _key(**cols):
    """Columns the model does not know are left out (Gegenprobe on the commit before)."""
    return TenantAPIKey(**{k: v for k, v in cols.items() if hasattr(TenantAPIKey, k)})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", '{"k1": "' + "x" * 40 + '"}')
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng, tables=[StorageObject.__table__, MediaGrant.__table__,
                                                 TenantAPIKey.__table__, User.__table__])
    S = sessionmaker(bind=eng)
    s = S()
    s.add(User(id=7, email="mensch@example.org", display_name="m", password_hash="", api_key="k-user-7",
               trust_level="user", device_ids=[]))
    s.add_all([
        _key(api_key=PROJECT, tenant_id="arkturian", label="project-api", is_active=True,
             sign_tenants="arkturian", sign_scopes=f"{CANVAS},aufgabe:*", publish_families="aufgabe",
             route_profile="project-uploader"),
        _key(api_key=STORY, tenant_id="arkturian", label="story-api", is_active=True,
             sign_tenants="arkturian", sign_scopes="story:radio", route_profile="project-uploader"),
        _key(api_key=CLOUD, tenant_id="arkturian", label="cloud", is_active=True, sign_tenants="arkturian"),
        _key(api_key=CHAT, tenant_id="arkturian", label="content-api chat", is_active=True,
             sign_tenants="arkturian", sign_scopes="chat:*", publish_families="chat", route_profile="chat-signer"),
    ])
    objs = {k: StorageObject(object_key=k, tenant_id="arkturian", encrypted=(k == "enc"), is_public=False,
                             owner_user_id=1, metadata_json={"private_media": True},
                             original_filename=f"{k}.pdf", mime_type="application/pdf", file_size_bytes=99)
            for k in ("person", "agent", "received", "enc", "on_canvas", "planted", "person2")}
    s.add_all(objs.values()); s.commit()
    for k, scope, via in (("person", PERSON, "upload"), ("agent", AGENT, "upload"),
                          ("received", OTHER, "upload"), ("received", PERSON, "share:" + OTHER),
                          ("enc", PERSON, "upload"), ("person2", PERSON, "upload"),
                          # someone else's file that ended up on the canvas scope
                          ("on_canvas", CANVAS, "admin"),
                          # a task binding that did not come from the publish step
                          ("planted", TASK, "admin")):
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


def _post(env, path, body, key=PROJECT):
    return env.c.post(path, headers={"X-API-KEY": key}, json=body)


def _publish(env, obj, src=PERSON, dst=(TASK,), key=PROJECT):
    return _post(env, "/storage/grants/share", {"tenant": "arkturian", "object_id": env.ids[obj],
                                                 "from_scope": src, "to_scopes": list(dst)}, key=key)


def _sign(env, obj, scope=TASK, key=PROJECT):
    r = _post(env, "/storage/sign", {"tenant": "arkturian", "scope": scope, "ids": [env.ids[obj]], "ttl": 300}, key=key)
    return r, (r.json().get("items") or [{}])[0] if r.status_code == 200 else {}


def _via(env, obj):
    s = env.S()
    try:
        return {g.scope: g.granted_via for g in s.query(MediaGrant).filter_by(object_id=env.ids[obj])}
    finally:
        s.close()


def _code(r):
    return r.json()["detail"]["code"]


# --- publish and sign for authorised people ------------------------------------------

@pytest.mark.parametrize("obj,src", [("person", PERSON), ("agent", AGENT)])
def test_own_file_goes_to_one_task_and_project_api_signs_it(env, obj, src):
    r = _publish(env, obj, src=src)
    assert r.status_code == 200 and r.json()["shared"] == [TASK]
    assert _via(env, obj)[TASK] == "share-ro:" + src
    r, item = _sign(env, obj)
    assert r.status_code == 200 and item.get("signed") is True, item


def test_person_named_by_e_mail(env):
    r = _post(env, "/storage/grants/share", {"tenant": "arkturian", "object_id": env.ids["person"],
                                              "from_person": "mensch@example.org", "to_scopes": [TASK]})
    assert r.status_code == 200 and r.json()["from_scope"] == PERSON
    assert r.json()["file"]["filename"] == "person.pdf"


# --- own_only stays where it was --------------------------------------------------------

def test_own_only_still_holds_on_the_canvas(env):
    r, item = _sign(env, "on_canvas", scope=CANVAS)
    assert r.status_code == 200 and item.get("error") == "not_granted"


def test_task_binding_not_made_by_the_publish_step_is_not_signed(env):
    r, item = _sign(env, "planted")
    assert r.status_code == 200 and item.get("error") == "not_granted"


def test_unpublished_file_is_not_signed_for_the_task(env):
    r, item = _sign(env, "person2")
    assert r.status_code == 200 and item.get("error") == "not_granted"


# --- misuse of /grants/share --------------------------------------------------------------

@pytest.mark.parametrize("obj,src,dst,code", [
    ("received", PERSON, (TASK,), "not_own_file"),
    ("enc", PERSON, (TASK,), "encrypted_publish_not_allowed"),
    ("person", "cloud-session:Fremd", (TASK,), "not_granted"),
    ("person", PERSON, (TASK, TASK_2), "grant_management_not_allowed"),   # exactly one target
    ("person", PERSON, (OTHER,), "grant_management_not_allowed"),         # project-api shares nothing else
    ("person", PERSON, ("chat:k-1",), "grant_management_not_allowed"),    # a foreign prefix
    ("person", TASK, (TASK_2,), "grant_management_not_allowed"),          # a task never passes a file on
])
def test_share_misuse_is_403_and_binds_nothing(env, obj, src, dst, code):
    before = _via(env, obj)
    r = _publish(env, obj, src=src, dst=dst)
    assert r.status_code == 403 and _code(r) == code
    assert _via(env, obj) == before


@pytest.mark.parametrize("key", [CLOUD, CHAT, STORY])
def test_no_other_key_publishes_to_a_task(env, key):
    r = _publish(env, "person", key=key)
    assert r.status_code == 403
    assert TASK not in _via(env, "person")


# --- aufgabe: is reserved ----------------------------------------------------------------

@pytest.mark.parametrize("key,code", [(CLOUD, "scope_reserved"), (CHAT, "scope_reserved"),
                                      (STORY, "scope_not_allowed")])
def test_only_project_api_signs_task_scopes(env, key, code):
    assert _publish(env, "person").status_code == 200
    r, _ = _sign(env, "person", key=key)
    assert r.status_code == 403 and _code(r) == code


def test_project_api_signs_no_foreign_prefix(env):
    r, _ = _sign(env, "person", scope="chat:k-1")
    assert r.status_code == 403 and _code(r) == "scope_reserved"
    r, _ = _sign(env, "person", scope="story:radio")
    assert r.status_code == 403 and _code(r) == "scope_not_allowed"


def test_upload_cannot_bind_a_task_scope():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        storage_routes._check_upload_scope(TASK)
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "scope_reserved"


# --- deleting a task ---------------------------------------------------------------------

def test_deleted_task_loses_its_bindings(env):
    assert _publish(env, "person").status_code == 200
    assert _publish(env, "agent", src=AGENT).status_code == 200
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": TASK})
    assert r.status_code == 200 and r.json()["dropped"] == 3          # person, agent, planted
    assert TASK not in _via(env, "person") and PERSON in _via(env, "person")


def test_removed_attachment_is_unbound(env):
    assert _publish(env, "person").status_code == 200
    r = _post(env, "/storage/grants/unshare", {"tenant": "arkturian", "object_id": env.ids["person"],
                                                "from_scope": PERSON, "scopes": [TASK]})
    assert r.status_code == 200 and r.json()["revoked"] == [TASK]
    r, item = _sign(env, "person")
    assert item.get("error") == "not_granted"


@pytest.mark.parametrize("key,scope,code", [
    (CLOUD, TASK, "scope_reserved"),
    (STORY, TASK, "grant_management_not_allowed"),
    (PROJECT, "cloud-session:X", "grant_management_not_allowed"),   # only inside its own scopes
])
def test_drop_without_the_right_is_403(env, key, scope, code):
    assert _publish(env, "person").status_code == 200
    r = _post(env, "/storage/grants/drop", {"tenant": "arkturian", "scope": scope}, key=key)
    assert r.status_code == 403 and _code(r) == code
    assert TASK in _via(env, "person")
