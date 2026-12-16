"""#7056/#7057: profile personen-ablage. A service that holds a person's token
(content-api for channels, drive-api for Drive) stores her own file for her.

Real REST path through main.app (route profiles, X-On-Behalf-Of). Only the
auth-api question about private accounts is a fake; encryption uses the test
backend. Checked: only principals/ensure and upload, always for a person,
private, no AI, no expiry, no binding named by the caller, the person's own
cloud-user scope bound by storage, private accounts encrypted, 50 MB limit,
and the publish step from_person afterwards.
"""
import base64
import json
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageObject, Tenant, TenantAPIKey, User  # noqa: E402

KEY = "k-personen-ablage-7056-xxxxxxxxxxxxxxxxxxxx"
CHAT = "k-chat-signer-7056-xxxxxxxxxxxxxxxxxxxxxxxx"
OPEN = "offen-7056@example.org"
PRIVAT = "privat-7056@example.org"
NEW = "neu-7056@example.org"
PAYLOAD = b"Datei fuer den Kanal, nicht oeffentlich\n" * 200


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage import encryption as E
    from storage import service
    from storage.service import generic_storage
    try:
        from storage import privat as P
    except ImportError:
        P = None

    _, pub = E.generate_recovery_keypair()
    monkeypatch.setenv("STORAGE_ENCRYPTION_BACKEND", "test")
    monkeypatch.setenv("STORAGE_ENCRYPTION_ALLOW_TEST_BACKEND", "1")
    monkeypatch.setenv("STORAGE_ENCRYPTION_TEST_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    monkeypatch.setenv("STORAGE_ENCRYPTION_RECOVERY_PUBKEY", base64.b64encode(pub).decode())
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", json.dumps({"k1": "x" * 40}))
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media" / "arkturian").mkdir(parents=True)
    E.DEK_CACHE.clear()

    queued = []

    async def _no_ai(*a, **k):
        queued.append(k)
        return None

    monkeypatch.setattr(service, "enqueue_ai_safety_and_transcoding", _no_ai)

    async def auth_api(art, wert):
        return wert in {PRIVAT}

    if P is not None and hasattr(P, "PrivatTor"):
        monkeypatch.setattr(P, "_tor", P.PrivatTor(P.PrivatKonten(auth_api), lambda: True))

    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    if s.query(Tenant).filter(Tenant.id == "arkturian").one_or_none() is None:
        s.add(Tenant(id="arkturian", display_name="arkturian"))
    s.add_all([
        User(email="system@api", display_name="s", password_hash="", api_key=None, trust_level="user", device_ids=[]),
        User(email=OPEN, display_name="o", password_hash="", api_key=None, trust_level="user", device_ids=[]),
        User(email=PRIVAT, display_name="p", password_hash="", api_key=None, trust_level="user", device_ids=[]),
    ])
    s.commit()
    s.add_all([
        TenantAPIKey(api_key=KEY, tenant_id="arkturian", label="content-api im Auftrag", is_active=True,
                     is_service=True, route_profile="personen-ablage"),
        TenantAPIKey(api_key=CHAT, tenant_id="arkturian", label="content-api chat", is_active=True,
                     sign_tenants="arkturian", sign_scopes="chat:*", publish_families="chat",
                     route_profile="chat-signer"),
    ])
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
        yield SimpleNamespace(c=TestClient(main.app, raise_server_exceptions=False), S=S, root=tmp_path / "up",
                              queued=queued)
    finally:
        main.app.dependency_overrides.clear()


def _obo(person=OPEN):
    return {"X-API-KEY": KEY, "X-On-Behalf-Of": person}


def _up(env, headers, body=PAYLOAD, **data):
    return env.c.post("/storage/upload", headers=headers, data={"private": "true", **data},
                      files={"file": ("kanal.txt", body, "text/plain")})


def _code(r):
    try:
        d = r.json().get("detail")
    except ValueError:
        return None
    return d.get("code") if isinstance(d, dict) else None


def _count(env):
    s = env.S()
    try:
        return s.query(StorageObject).count()
    finally:
        s.close()


def _uid(env, email):
    s = env.S()
    try:
        return s.query(User).filter(User.email == email).one().id
    finally:
        s.close()


def test_upload_for_a_person_is_hers_private_and_bound_to_her(env):
    r = _up(env, _obo())
    assert r.status_code == 200, r.text
    oid = r.json()["id"]
    s = env.S()
    try:
        obj = s.get(StorageObject, oid)
        grants = {(g.scope, g.granted_via) for g in s.query(MediaGrant).filter(MediaGrant.object_id == oid)}
        assert obj.owner_user_id == _uid(env, OPEN)
        assert obj.is_public is False and obj.expires_at is None and not obj.encrypted
        assert (obj.metadata_json or {}).get("private_media") is True
    finally:
        s.close()
    assert grants == {(f"cloud-user:{_uid(env, OPEN)}", "upload")}
    assert all((q.get("ai_mode") or "none") == "none" for q in env.queued)


def test_private_account_is_encrypted_without_asking(env):
    r = _up(env, _obo(PRIVAT))
    assert r.status_code == 200, r.text
    assert r.json().get("encrypted") is True
    assert not any(p.is_file() and PAYLOAD[:30] in p.read_bytes() for p in env.root.rglob("*"))


def test_publish_step_from_person_works_afterwards(env):
    oid = _up(env, _obo()).json()["id"]
    r = env.c.post("/storage/grants/share", headers={"X-API-KEY": CHAT},
                   json={"tenant": "arkturian", "object_id": oid, "from_person": OPEN, "to_scopes": ["chat:k-1"]})
    assert r.status_code == 200 and r.json()["shared"] == ["chat:k-1"], r.text


@pytest.mark.parametrize("data", [
    {"is_public": "true"},
    {"private": "false"},
    {"ai_mode": "safety"},
    {"analyze": "true"},
    {"ttl_hours": "24"},
    {"grant_scope": "cloud-session:Fremd"},
    {"grant_scope": "cloud-user:1"},
    {"collection_id": "x"},
    {"link_id": "x"},
    {"reuse_existing": "true"},
    {"visibility_level": "intern"},
    {"owner_email": PRIVAT},
    {"storage_mode": "reference"},
])
def test_refused_fields_store_nothing(env, data):
    r = _up(env, _obo(), **data)
    assert r.status_code == 403 and _code(r) == "ingest_upload_refused", (data, r.status_code, r.text)
    assert _count(env) == 0


def test_without_person_nothing_happens(env):
    r = _up(env, {"X-API-KEY": KEY})
    assert r.status_code == 403 and _code(r) == "on_behalf_required"
    r = env.c.post("/storage/principals/ensure", headers={"X-API-KEY": KEY}, json={"email": NEW})
    assert r.status_code == 403 and _code(r) == "on_behalf_required"
    assert _count(env) == 0


def test_too_large_is_refused_before_storing(env):
    from storage import route_profiles
    big = b"x" * (route_profiles.PERSONEN_ABLAGE_MAX_BYTES + 1)
    r = _up(env, _obo(), body=big)
    assert r.status_code == 413 and _code(r) == "upload_too_large", r.text[:200]
    assert _count(env) == 0


def test_exactly_the_limit_is_accepted(env):
    from storage import route_profiles
    r = _up(env, _obo(), body=b"y" * route_profiles.PERSONEN_ABLAGE_MAX_BYTES)
    assert r.status_code == 200, r.text[:200]


def test_ensure_creates_only_the_acting_person(env):
    r = env.c.post("/storage/principals/ensure", headers=_obo(NEW), json={"email": NEW})
    assert r.status_code == 200, r.text
    r = env.c.post("/storage/principals/ensure", headers=_obo(NEW), json={"email": "jemand-anderes@example.org"})
    assert r.status_code == 403 and _code(r) == "principal_mismatch"
    s = env.S()
    try:
        assert s.query(User).filter(User.email == "jemand-anderes@example.org").count() == 0
    finally:
        s.close()
    assert _up(env, _obo(NEW)).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("GET", "/storage/list"),
    ("GET", "/storage/media/1"),
    ("DELETE", "/storage/objects/1"),
    ("POST", "/storage/sign"),
    ("POST", "/storage/grants/share"),
    ("POST", "/storage/upload-ticket"),
    ("PUT", "/storage/upload-stream"),
    ("PUT", "/storage/files/1"),
])
def test_nothing_else_is_reachable(env, method, path):
    oid = _up(env, _obo()).json()["id"]
    r = env.c.request(method, path.replace("/1", f"/{oid}"), headers=_obo())
    assert r.status_code == 403 and _code(r) == "route_profile_denied", (method, path, r.status_code)


def test_service_keys_creates_personen_ablage_as_service_key(tmp_path):
    from scripts import service_keys as cli
    from storage.env_file import EnvFile
    eng = create_engine(f"sqlite:///{tmp_path/'k.db'}")
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    s.add(Tenant(id="ele", display_name="ele"))
    s.commit()
    s.close()
    envfile = tmp_path / "content.env"
    out = __import__("io").StringIO()
    rc = cli.main(["create", "--profile", "personen-ablage", "--tenant", "ele", "--label", "content-api im Auftrag",
                   "--env-file", str(envfile), "--var", "STORAGE_PERSON_UPLOAD_KEY"], session_factory=S, out=out)
    assert rc == 0, out.getvalue()
    value = EnvFile(envfile).get("STORAGE_PERSON_UPLOAD_KEY")
    assert value and value not in out.getvalue()
    row = S().query(TenantAPIKey).filter_by(api_key=value).one()
    assert (row.route_profile, row.is_service, row.sign_tenants, row.sign_scopes, row.publish_families) == \
        ("personen-ablage", True, None, None, None)
    assert not (row.may_assert_origin or row.may_assert_scope or row.may_set_owner)
    rc = cli.main(["create", "--profile", "personen-ablage", "--tenant", "ele", "--label", "x", "--scope", "chat:*",
                   "--env-file", str(tmp_path / "b.env"), "--var", "V"], session_factory=S, out=out)
    assert rc == 2
