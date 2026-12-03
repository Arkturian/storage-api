"""6701/I32: the owner herself, in the portal, makes a plaintext copy of an own
encrypted image for a post. Agents and strangers cannot.

Real path: POST /storage/objects/{id}/klartext-kopie with X-API-KEY,
X-On-Behalf-Of and X-Mensch-Direkt through auth.get_current_user; test KMS
backend, no credentials of a real instance.
"""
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

from models import StorageObject, TenantAPIKey, User  # noqa: E402
from public_default_fixture import PUBLIC_DEFAULT_TEST  # noqa: E402

IMAGE = b"\x89PNG\r\n\x1a\n" + b"bild-der-inhaberin" * 400
PERSON = "inhaberin@example.org"
OTHER = "fremde@example.org"
OWNER_KEY = "k-person-i32"
OTHER_KEY = "k-other-i32"
PORTAL = "k-portal-i32"       # cloud-api portal key: is_service + may_assert_mensch
SERVICE = "k-service-i32"     # another service key: is_service only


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
    from models import Base
    Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    import database
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add_all([
        User(email=PERSON, display_name="i", password_hash="", api_key=OWNER_KEY, trust_level="user", device_ids=[]),
        User(email=OTHER, display_name="f", password_hash="", api_key=OTHER_KEY, trust_level="user", device_ids=[]),
        User(email="system@api", display_name="s", password_hash="", api_key=PUBLIC_DEFAULT_TEST,
             trust_level="admin", device_ids=[]),
        TenantAPIKey(api_key=PORTAL, tenant_id="arkturian", label="cloud-api portal", is_active=True,
                     is_service=True, may_assert_mensch=True),
        TenantAPIKey(api_key=SERVICE, tenant_id="arkturian", label="comm", is_active=True, is_service=True),
    ])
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
    c = TestClient(app)
    r = c.post("/storage/upload", headers={"X-API-KEY": OWNER_KEY},
               files={"file": ("urlaub.png", IMAGE, "image/png")}, data={"encrypted": "true"})
    assert r.status_code == 200 and r.json()["encrypted"] is True, r.text
    yield SimpleNamespace(c=c, S=S, oid=r.json()["id"])


DIREKT = {"X-API-KEY": PORTAL, "X-On-Behalf-Of": PERSON, "X-Mensch-Direkt": "1"}


def _copy(env, headers, oid=None):
    return env.c.post(f"/storage/objects/{oid or env.oid}/klartext-kopie", headers=headers)


def _count(env):
    s = env.S()
    try:
        return s.query(StorageObject).count()
    finally:
        s.close()


def test_owner_in_portal_gets_a_private_plaintext_copy(env):
    r = _copy(env, DIREKT)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kopie_von"] == env.oid and body["encrypted"] is False and body["created"] is True
    s = env.S()
    copy, orig = s.get(StorageObject, body["id"]), s.get(StorageObject, env.oid)
    owner = s.query(User.id).filter(User.email == PERSON).scalar()
    assert copy.owner_user_id == owner and not copy.encrypted and not copy.is_public
    assert copy.metadata_json["private_media"] is True and copy.metadata_json["kopie_von"] == env.oid
    assert copy.original_filename == "urlaub.png"
    assert orig.encrypted is True                        # the original stays encrypted
    s.close()
    got = env.c.get(f"/storage/media/{body['id']}", headers={"X-API-KEY": OWNER_KEY})
    assert got.status_code == 200 and got.content == IMAGE
    assert env.c.get(f"/storage/media/{body['id']}").status_code in (401, 403)   # not public


def test_second_call_returns_the_same_copy(env):
    first = _copy(env, DIREKT).json()["id"]
    before = _count(env)
    r = _copy(env, DIREKT)
    assert r.status_code == 200 and r.json() == {"id": first, "kopie_von": env.oid, "encrypted": False,
                                                 "created": False}
    assert _count(env) == before


@pytest.mark.parametrize("headers", [
    {"X-API-KEY": PORTAL, "X-On-Behalf-Of": PERSON},                              # agent route: no assurance
    {"X-API-KEY": PORTAL, "X-On-Behalf-Of": PERSON, "X-Mensch-Direkt": "true"},   # only the exact value
    {"X-API-KEY": SERVICE, "X-On-Behalf-Of": PERSON, "X-Mensch-Direkt": "1"},     # key without the flag
    {"X-API-KEY": PORTAL, "X-Mensch-Direkt": "1"},                                # no person
    {"X-API-KEY": OWNER_KEY, "X-Mensch-Direkt": "1"},                             # her own key, not the portal
], ids=["agent", "wrong_value", "no_flag", "no_person", "own_key"])
def test_without_the_assurance_403_and_nothing_stored(env, headers):
    before = _count(env)
    r = _copy(env, headers)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "mensch_direkt_noetig"
    assert _count(env) == before


def test_another_person_gets_404(env):
    before = _count(env)
    r = _copy(env, {**DIREKT, "X-On-Behalf-Of": OTHER})
    assert r.status_code == 404
    assert _count(env) == before


def test_plaintext_object_409_and_non_image_415(env):
    plain = env.c.post("/storage/upload", headers={"X-API-KEY": OWNER_KEY},
                       files={"file": ("offen.png", IMAGE, "image/png")}, data={"reuse_existing": "false"})
    assert plain.status_code == 200, plain.text
    r = _copy(env, DIREKT, oid=plain.json()["id"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "nicht_verschluesselt"
    pdf = env.c.post("/storage/upload", headers={"X-API-KEY": OWNER_KEY},
                     files={"file": ("brief.pdf", b"%PDF-1.4 geheim", "application/pdf")}, data={"encrypted": "true"})
    assert pdf.status_code == 200, pdf.text
    r = _copy(env, DIREKT, oid=pdf.json()["id"])
    assert r.status_code == 415 and r.json()["detail"]["code"] == "nur_bilder"


def test_object_without_tenant_gets_no_copy_4870(env):
    """#4870: an old object without tenant_id was decrypted and copied under the
    hard-coded operator tenant. Now: 409 mandant_unbekannt, nothing stored."""
    s = env.S()
    s.get(StorageObject, env.oid).tenant_id = None
    s.commit()
    s.close()
    before = _count(env)
    r = _copy(env, DIREKT)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "mandant_unbekannt"
    assert _count(env) == before


def test_copy_keeps_the_objects_own_tenant_4870(env):
    """Positive control: an encrypted image of another tenant gets its copy under that tenant."""
    from tenancy.config import get_tenant_id, get_tenant_id_optional
    env.c.app.dependency_overrides[get_tenant_id] = lambda: "p3"
    env.c.app.dependency_overrides[get_tenant_id_optional] = lambda: "p3"
    r = env.c.post("/storage/upload", headers={"X-API-KEY": OWNER_KEY},
                   files={"file": ("p3.png", IMAGE, "image/png")}, data={"encrypted": "true"})
    assert r.status_code == 200 and r.json()["encrypted"] is True, r.text
    oid = r.json()["id"]
    s = env.S()
    assert s.get(StorageObject, oid).tenant_id == "p3"
    s.close()
    c = _copy(env, DIREKT, oid)
    assert c.status_code == 201, c.text
    s = env.S()
    copy = s.get(StorageObject, c.json()["id"])
    assert copy.tenant_id == "p3" and copy.metadata_json["tenant_id"] == "p3"
    s.close()
    got = env.c.get(f"/storage/media/{c.json()['id']}", headers={"X-API-KEY": OWNER_KEY})
    assert got.status_code == 200 and got.content == IMAGE
