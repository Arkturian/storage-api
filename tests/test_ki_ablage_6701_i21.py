"""6701/I21: the ki-ablage profile. api-ai stores results of private accounts
encrypted, X-On-Behalf-Of the owner, and can never read them back.

Real path: main.app with the route-profile gate, X-API-KEY and X-On-Behalf-Of
through auth.get_current_user, no credentials of a real instance. The walk
over every other route is in test_route_profiles_3631.py. The profile name is
spelled out here so the test runs (and fails) against the code before it.
"""
import base64
import secrets
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402
from tests.test_route_profiles_3631 import AGENT, _count, env  # noqa: E402,F401
from tests.test_service_keys_4359 import db, run  # noqa: E402,F401

KI = "k-ki-ablage-i21"
PERSON = "privat@example.org"
PAYLOAD = b"Ergebnis vertraulich\n" * 200


@pytest.fixture
def ki(env, monkeypatch):
    from storage import encryption as E
    c, _, eng = env
    _, pub = E.generate_recovery_keypair()
    monkeypatch.setenv("STORAGE_ENCRYPTION_BACKEND", "test")
    monkeypatch.setenv("STORAGE_ENCRYPTION_ALLOW_TEST_BACKEND", "1")
    monkeypatch.setenv("STORAGE_ENCRYPTION_TEST_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    monkeypatch.setenv("STORAGE_ENCRYPTION_RECOVERY_PUBKEY", base64.b64encode(pub).decode())
    E.DEK_CACHE.clear()
    from sqlalchemy.orm import Session
    with Session(eng) as s:
        s.add(User(email=PERSON, display_name="p", password_hash="", api_key="k-person-i21",
                   trust_level="user", device_ids=[]))
        s.add(TenantAPIKey(api_key=KI, tenant_id="david", label="api-ai ki-ablage", is_active=True,
                           is_service=True, route_profile="ki-ablage"))
        s.commit()
    return c, eng


H = {"X-API-KEY": KI, "X-On-Behalf-Of": PERSON}


def _store(c, headers=None, files=True, **fields):
    data = {"encrypted": "true", "private": "true", "is_public": "false", "reuse_existing": "false",
            "context": "ai:genimage", "grant_scope": AGENT, **fields}
    data = {k: v for k, v in data.items() if v is not None}
    return c.post("/storage/upload", headers=headers if headers is not None else H, data=data,
                  files={"file": ("ergebnis.png", PAYLOAD, "image/png")} if files else None)


def _objects(eng):
    return _count(eng, "SELECT count(*) FROM storage_objects")


def test_stores_encrypted_for_the_person_and_binds_her_agent(ki):
    c, eng = ki
    r = _store(c)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["encrypted"] is True
    oid = body["id"]
    from sqlalchemy.orm import Session
    with Session(eng) as s:
        owner = s.query(User.email).join(StorageObject, StorageObject.owner_user_id == User.id) \
            .filter(StorageObject.id == oid).scalar()
        scopes = [g.scope for g in s.query(MediaGrant).filter(MediaGrant.object_id == oid)]
    assert owner == PERSON
    assert scopes == [AGENT]


@pytest.mark.parametrize("method,path", [
    ("GET", "/storage/media/{oid}"), ("GET", "/storage/objects/{oid}"), ("DELETE", "/storage/objects/{oid}"),
    ("GET", "/storage/list"), ("POST", "/storage/objects/{oid}/grants"), ("POST", "/storage/sign"),
])
def test_the_key_never_reads_or_manages_it_afterwards(ki, method, path):
    c, eng = ki
    oid = _store(c).json()["id"]
    for headers in (H, {"X-API-KEY": KI}):
        r = c.request(method, path.format(oid=oid), headers=headers, json={})
        assert r.status_code == 403, (headers, r.text)
        assert r.json()["detail"]["code"] == "route_profile_denied"
    assert _count(eng, "SELECT count(*) FROM storage_objects WHERE id=:o", o=oid) == 1


@pytest.mark.parametrize("case", [
    "no_on_behalf", "plaintext", "encrypted_false", "public", "foreign_scope", "ai", "focal", "owner_email",
    "reuse_default",
])
def test_refused_uploads_store_nothing(ki, case):
    c, eng = ki
    before = _objects(eng)
    if case == "no_on_behalf":
        r = _store(c, headers={"X-API-KEY": KI})
    elif case == "plaintext":
        r = _store(c, encrypted=None)
    elif case == "encrypted_false":
        r = _store(c, encrypted="false")
    elif case == "public":
        r = _store(c, is_public="true")
    elif case == "foreign_scope":
        r = _store(c, grant_scope="content-post:1")
    elif case == "ai":
        r = _store(c, ai_mode="safety")
    elif case == "reuse_default":
        # The upload default (true) could hand back an existing, maybe plaintext object of hers.
        r = _store(c, reuse_existing=None)
    elif case == "focal":
        r = _store(c, headers={**H, "X-Compute-Focal": "true"})
    else:
        r = _store(c, owner_email="other@example.org")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "ingest_upload_refused"
    assert _objects(eng) == before


def test_service_keys_creates_ki_ablage_as_service_key(db, tmp_path):
    envfile = tmp_path / "etc" / "storage-ki-ablage.env"
    code, (res,), _ = run(db, "create", "--profile", "ki-ablage", "--tenant", "p3", "--label", "api-ai ki-ablage",
                          "--env-file", str(envfile), "--var", "STORAGE_KI_ABLAGE_SCHLUESSEL")
    assert code == 0 and res["action"] == "created", res
    from storage.env_file import EnvFile
    value = EnvFile(envfile).get("STORAGE_KI_ABLAGE_SCHLUESSEL")
    row = db().query(TenantAPIKey).filter_by(api_key=value).one()
    assert (row.route_profile, row.is_service, row.sign_scopes) == ("ki-ablage", True, None)


def test_service_keys_refuses_scopes_for_ki_ablage(db, tmp_path):
    code, (res,), _ = run(db, "create", "--profile", "ki-ablage", "--tenant", "p3", "--label", "x",
                          "--env-file", str(tmp_path / "k.env"), "--var", "V", "--scope", AGENT)
    assert code == 2


def test_other_profiles_stay_without_on_behalf(db, tmp_path):
    code, (res,), _ = run(db, "create", "--profile", "ingest", "--tenant", "p3", "--label", "comm",
                          "--env-file", str(tmp_path / "i.env"), "--var", "V")
    assert code == 0
    assert db().query(TenantAPIKey).filter_by(route_profile="ingest").one().is_service in (False, None)
