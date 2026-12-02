"""#4821: profile portal-dienst for the cloud-api of a customer instance.

Exactly the five calls of cloud-api private_media.py, always X-On-Behalf-Of a
person: ensure the principal, store privately, read, list, delete. Nothing
public, no sign, no grants, no klartext-kopie, nothing as its own account.
service_keys.py creates it with is_service and may_assert_origin and narrows a
hand-made key with exactly these flags to the profile.
"""
import json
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
from models import Tenant, TenantAPIKey, User  # noqa: E402

PORTAL = "k-portal-dienst-4821-xxxxxxxxxxxxxxxxxxxxxx"
PERSON = "person-4821@example.org"
OBO = {"X-API-KEY": PORTAL, "X-On-Behalf-Of": PERSON}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage import service
    from storage.service import generic_storage

    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media").mkdir(parents=True)

    async def _no_ai(*a, **k):
        return None

    monkeypatch.setattr(service, "enqueue_ai_safety_and_transcoding", _no_ai)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    if s.query(Tenant).filter(Tenant.id == "arkturian").one_or_none() is None:
        s.add(Tenant(id="arkturian", display_name="arkturian"))
    s.add(User(email="system@api", display_name="s", password_hash="", api_key=None, trust_level="user", device_ids=[]))
    s.commit()
    s.add(TenantAPIKey(api_key=PORTAL, tenant_id="arkturian", label="portal-dienst test", is_active=True,
                       is_service=True, may_assert_origin=True, route_profile="portal-dienst"))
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
        yield TestClient(main.app, raise_server_exceptions=False), S
    finally:
        main.app.dependency_overrides.clear()


def _code(r):
    try:
        d = r.json().get("detail")
    except ValueError:
        return None
    return d.get("code") if isinstance(d, dict) else None


def _ensure(c):
    r = c.post("/storage/principals/ensure", headers=OBO, json={"email": PERSON, "display_name": "p"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _upload(c, headers=OBO, **fields):
    data = {"context": "cloud-portal", "private": "true", "is_public": "false", "reuse_existing": "false",
            "ai_mode": "none", **fields}
    return c.post("/storage/upload", headers={**headers, "X-Caller-Tenant": "arkturian"}, data=data,
                  files={"file": ("a.txt", b"portal 4821", "text/plain")})


def test_the_five_calls_work_on_behalf_of_a_person(env):
    c, _ = env
    _ensure(c)
    r = _upload(c)
    assert r.status_code == 200, r.text
    assert r.json().get("origin_tenant") == "arkturian"
    oid = r.json()["id"]
    assert c.get("/storage/list", headers=OBO, params={"mine": "true"}).status_code == 200
    assert c.get(f"/storage/media/{oid}", headers=OBO).status_code == 200
    assert c.delete(f"/storage/{oid}", headers=OBO).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("POST", "/storage/principals/ensure"),
    ("GET", "/storage/list"),
    ("GET", "/storage/media/1"),
    ("DELETE", "/storage/1"),
])
def test_without_on_behalf_of_nothing_goes(env, method, path):
    c, _ = env
    r = c.request(method, path, headers={"X-API-KEY": PORTAL}, json={"email": PERSON})
    assert r.status_code == 403, r.text
    assert _code(r) == "on_behalf_required"


def test_upload_without_on_behalf_of_is_refused(env):
    c, _ = env
    r = _upload(c, headers={"X-API-KEY": PORTAL})
    assert r.status_code == 403, r.text


@pytest.mark.parametrize("fields", [{"private": "false"}, {"is_public": "true"}, {"visibility_level": "intern"}])
def test_only_private_uploads(env, fields):
    c, _ = env
    _ensure(c)
    r = _upload(c, **fields)
    assert r.status_code == 403, r.text
    assert _code(r) == "ingest_upload_refused"


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/storage/sign", {"object_id": 1}),
    ("POST", "/storage/grants/share", {}),
    ("POST", "/storage/objects/1/klartext-kopie", None),
    ("GET", "/storage/objects/1", None),
    ("PATCH", "/storage/objects/1", {}),
    ("POST", "/storage/upload-ticket", None),
])
def test_everything_else_is_outside_the_profile(env, method, path, body):
    c, _ = env
    r = c.request(method, path, headers=OBO, json=body)
    assert r.status_code == 403, r.text
    assert _code(r) == "route_profile_denied"


# -- service_keys.py -----------------------------------------------------------

def _svc(S):
    from storage.service_keys import ServiceKeyService
    return S(), ServiceKeyService


def _envfile(tmp_path, value=None):
    from storage.env_file import EnvFile
    p = tmp_path / "cloud.env"
    p.write_text(f"STORAGE_SERVICE_API_KEY={value}\n" if value else "OTHER=1\n")
    p.chmod(0o600)
    return EnvFile(p)


def test_create_sets_service_and_origin_then_unchanged(env, tmp_path):
    _, S = env
    db, Svc = _svc(S)
    ef = _envfile(tmp_path)
    out = Svc(db).create(profile="portal-dienst", tenant_id="arkturian", scopes=[], label="cloud-api",
                         env_file=ef, var="STORAGE_SERVICE_API_KEY")
    assert out.action == "created" and out.key.route_profile == "portal-dienst"
    row = db.query(TenantAPIKey).filter(TenantAPIKey.api_key == ef.get("STORAGE_SERVICE_API_KEY")).one()
    assert row.is_service and row.may_assert_origin and not row.may_assert_mensch and not row.sign_tenants
    again = Svc(db).create(profile="portal-dienst", tenant_id="arkturian", scopes=[], label="cloud-api",
                           env_file=ef, var="STORAGE_SERVICE_API_KEY")
    assert again.action == "unchanged"
    db.close()


def _hand_row(S, value, **extra):
    s = S()
    s.add(TenantAPIKey(api_key=value, tenant_id="arkturian", label="von Hand", is_active=True,
                       is_service=True, may_assert_origin=True, **extra))
    s.commit()
    s.close()


def test_hand_key_is_narrowed_to_the_profile(env, tmp_path):
    c, S = env
    hand = "k-hand-4821-yyyyyyyyyyyyyyyyyyyyyyyyyyyyyy"
    _hand_row(S, hand)
    db, Svc = _svc(S)
    ef = _envfile(tmp_path, hand)
    out = Svc(db).create(profile="portal-dienst", tenant_id="arkturian", scopes=[], label="cloud-api",
                         env_file=ef, var="STORAGE_SERVICE_API_KEY")
    assert out.action == "narrowed"
    assert ef.get("STORAGE_SERVICE_API_KEY") == hand  # same value, no restart of the cloud-api
    db.close()
    r = c.post("/storage/sign", headers={"X-API-KEY": hand, "X-On-Behalf-Of": PERSON}, json={"object_id": 1})
    assert _code(r) == "route_profile_denied"


@pytest.mark.parametrize("extra", [{"may_assert_mensch": True}, {"sign_tenants": "arkturian"},
                                   {"acts_as_email": "system@api"}, {"may_assert_scope": True}])
def test_hand_key_with_more_rights_is_not_adopted(env, tmp_path, extra):
    _, S = env
    hand = "k-hand-mehr-4821-zzzzzzzzzzzzzzzzzzzzzzzzz"
    _hand_row(S, hand, **extra)
    db, Svc = _svc(S)
    from storage.service_keys import ServiceKeyError
    with pytest.raises(ServiceKeyError) as e:
        Svc(db).create(profile="portal-dienst", tenant_id="arkturian", scopes=[], label="cloud-api",
                       env_file=_envfile(tmp_path, hand), var="STORAGE_SERVICE_API_KEY")
    assert e.value.code == "var_in_use"
    db.close()


def test_other_profiles_never_adopt(env, tmp_path):
    _, S = env
    hand = "k-hand-ingest-4821-wwwwwwwwwwwwwwwwwwwwwww"
    _hand_row(S, hand)
    db, Svc = _svc(S)
    from storage.service_keys import ServiceKeyError
    with pytest.raises(ServiceKeyError) as e:
        Svc(db).create(profile="ingest", tenant_id="arkturian", scopes=[], label="comm",
                       env_file=_envfile(tmp_path, hand), var="STORAGE_SERVICE_API_KEY")
    assert e.value.code == "var_in_use"
    db.close()
