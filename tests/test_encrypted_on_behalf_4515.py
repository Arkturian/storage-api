"""#4515: a service key acting X-On-Behalf-Of a person gets no bytes of that
person's encrypted objects.

X-On-Behalf-Of makes the service act AS the person, so the plain owner check
let any is_service key (comm, content, 3d-presenter, cloud BFF) read the
person's encrypted bytes. Encrypted bytes go to the owner's own key or a signed
link only (minted by the one may_sign_encrypted key). Uploading on behalf
stays allowed — Projekt 39/I6: "Dienstupload im Auftrag landet verschlüsselt
bei der Inhaberin, Dienst bekommt danach 403".

Real auth path: X-API-KEY and X-On-Behalf-Of go through auth.get_current_user,
no credentials of a real instance."""
import base64
import json
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from models import Base, StorageObject, TenantAPIKey, User  # noqa: E402
from public_default_fixture import PUBLIC_DEFAULT_TEST  # noqa: E402

PAYLOAD = b"Befund vertraulich\n" * 5000
OWNER_KEY = "k-owner-4515"
SERVICE_KEY = "k-comm-4515"
PERSON = "maria@example.org"


@pytest.fixture
def env(tmp_path, monkeypatch):
    import auth
    import config
    from storage import encryption as E
    from storage import routes as R
    from storage.service import generic_storage

    monkeypatch.setattr(config.settings, "API_KEY", PUBLIC_DEFAULT_TEST)
    monkeypatch.setattr(auth.settings, "API_KEY", PUBLIC_DEFAULT_TEST)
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

    eng = create_engine(f"sqlite:///{tmp_path/'t.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    import database
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add_all([
        User(email=PERSON, display_name="m", password_hash="", api_key=OWNER_KEY, trust_level="user", device_ids=[]),
        User(email="system@api", display_name="s", password_hash="", api_key=PUBLIC_DEFAULT_TEST,
             trust_level="admin", device_ids=[]),
    ])
    s.add(TenantAPIKey(api_key=SERVICE_KEY, tenant_id="arkturian", label="comm test", is_active=True,
                       is_service=True))
    s.commit()
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    from database import get_db
    from tenancy.config import get_tenant_id, get_tenant_id_optional
    app = FastAPI()
    app.include_router(R.router, prefix="/storage")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_tenant_id_optional] = lambda: "arkturian"
    app.dependency_overrides[get_tenant_id] = lambda: "arkturian"
    yield SimpleNamespace(c=TestClient(app), S=S)


def _upload(env, headers):
    r = env.c.post("/storage/upload", headers=headers,
                   files={"file": ("Befund.pdf", PAYLOAD, "application/pdf")},
                   data={"encrypted": "true"})
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    return r.json()["id"]


ON_BEHALF = {"X-API-KEY": SERVICE_KEY, "X-On-Behalf-Of": PERSON}
OWNER = {"X-API-KEY": OWNER_KEY}


def test_service_uploads_on_behalf_then_gets_403(env):
    oid = _upload(env, ON_BEHALF)
    s = env.S()
    owner_id = s.query(User.id).filter(User.email == PERSON).scalar()
    assert s.get(StorageObject, oid).owner_user_id == owner_id
    s.close()
    r = env.c.get(f"/storage/media/{oid}", headers=ON_BEHALF)
    assert r.status_code == 403, r.status_code
    assert r.json()["detail"]["code"] == "encrypted_on_behalf_denied"
    assert PAYLOAD[:20] not in r.content


def test_on_behalf_range_and_head_also_refused(env):
    oid = _upload(env, OWNER)
    assert env.c.get(f"/storage/media/{oid}", headers={**ON_BEHALF, "Range": "bytes=0-99"}).status_code == 403
    assert env.c.head(f"/storage/media/{oid}", headers=ON_BEHALF).status_code == 403


def test_owner_own_key_still_reads(env):
    oid = _upload(env, ON_BEHALF)
    r = env.c.get(f"/storage/media/{oid}", headers=OWNER)
    assert r.status_code == 200 and r.content == PAYLOAD


def test_signed_link_still_reads(env):
    from storage import signing
    oid = _upload(env, ON_BEHALF)
    r = env.c.get(f"/storage/media/{oid}", params=signing.sign(oid, 300))
    assert r.status_code == 200 and r.content == PAYLOAD


def test_service_without_on_behalf_refused(env):
    oid = _upload(env, ON_BEHALF)
    assert env.c.get(f"/storage/media/{oid}", headers={"X-API-KEY": SERVICE_KEY}).status_code in (401, 403)


def test_on_behalf_plain_object_unchanged(env):
    r = env.c.post("/storage/upload", headers=ON_BEHALF,
                   files={"file": ("plain.txt", b"hallo", "text/plain")}, data={"is_public": "false"})
    assert r.status_code == 200, r.text
    r = env.c.get(f"/storage/media/{r.json()['id']}", headers=ON_BEHALF)
    assert r.status_code == 200 and r.content == b"hallo"
