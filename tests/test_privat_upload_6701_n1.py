"""Projekt 39 N1: an upload that belongs to a private account is always
stored encrypted, also with encrypted=false; ways that cannot be encrypted
are refused with 422; an unknown status stores nothing (503).

Real REST path (/storage/upload with X-API-KEY and X-On-Behalf-Of through
auth.get_current_user). Only the auth-api question (I3) is replaced by a
fake; no credentials of a real instance."""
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

PAYLOAD = b"Tagebuch privat, nicht fuer fremde Augen\n" * 4000
PRIVATE_PERSON = "privat@example.org"
OPEN_PERSON = "offen@example.org"
PRIVATE_AGENT = "PrivatAgent"
OWNER_KEY = "k-owner-6701"
OPEN_KEY = "k-open-6701"
SERVICE_KEY = "k-comm-6701"


@pytest.fixture
def env(tmp_path, monkeypatch):
    import auth
    import config
    from storage import encryption as E
    from storage import routes as R
    try:  # tolerant, so the counter-check against the commit before N1 fails on behaviour, not on import
        from storage import privat as P
    except ImportError:
        P = None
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

    asked = []
    state = SimpleNamespace(schalter=True, down=False)

    async def auth_api(art, wert):
        asked.append((art, wert))
        if state.down:
            raise P.PrivatStatusUnbekannt("auth-api http 503")  # noqa: only reached with N1
        return wert in (PRIVATE_PERSON, PRIVATE_AGENT)

    if P is not None and hasattr(P, "PrivatTor"):
        monkeypatch.setattr(P, "_tor", P.PrivatTor(P.PrivatKonten(auth_api), lambda: state.schalter))

    eng = create_engine(f"sqlite:///{tmp_path/'t.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    import database
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add_all([
        User(email=PRIVATE_PERSON, display_name="p", password_hash="", api_key=OWNER_KEY, trust_level="user", device_ids=[]),
        User(email=OPEN_PERSON, display_name="o", password_hash="", api_key=OPEN_KEY, trust_level="user", device_ids=[]),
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
    yield SimpleNamespace(c=TestClient(app), S=S, asked=asked, state=state, root=tmp_path / "up")


ON_BEHALF_PRIVATE = {"X-API-KEY": SERVICE_KEY, "X-On-Behalf-Of": PRIVATE_PERSON}
ON_BEHALF_OPEN = {"X-API-KEY": SERVICE_KEY, "X-On-Behalf-Of": OPEN_PERSON}


def _post(env, headers, **data):
    return env.c.post("/storage/upload", headers=headers,
                      files={"file": ("tagebuch.txt", PAYLOAD, "text/plain")},
                      data={"encrypted": "false", **data})


def _plaintext_on_disk(env) -> bool:
    return any(p.is_file() and PAYLOAD[:40] in p.read_bytes() for p in env.root.rglob("*"))


def _objects(env) -> int:
    s = env.S()
    try:
        return s.query(StorageObject).count()
    finally:
        s.close()


def test_on_behalf_of_private_person_is_encrypted_although_asked_plain(env):
    r = _post(env, ON_BEHALF_PRIVATE)
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert not _plaintext_on_disk(env)
    # the service that stored it gets no bytes back (#4515)
    r2 = env.c.get(f"/storage/media/{r.json()['id']}", headers=ON_BEHALF_PRIVATE)
    assert r2.status_code == 403
    assert r2.json()["detail"]["code"] == "encrypted_on_behalf_denied"


def test_private_agent_scope_is_encrypted(env):
    r = _post(env, {"X-API-KEY": OPEN_KEY}, grant_scope=f"cloud-session:{PRIVATE_AGENT}")
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert ("agent", PRIVATE_AGENT) in env.asked
    assert not _plaintext_on_disk(env)


def test_open_account_stays_as_before(env):
    r = _post(env, ON_BEHALF_OPEN)
    assert r.status_code == 200, r.text
    assert not r.json().get("encrypted")
    assert ("email", OPEN_PERSON) in env.asked


def test_switch_off_asks_nobody(env):
    env.state.schalter = False
    r = _post(env, ON_BEHALF_PRIVATE)
    assert r.status_code == 200, r.text
    assert not r.json().get("encrypted")
    assert env.asked == []


def test_unknown_status_stores_nothing(env):
    env.state.down = True
    r = _post(env, ON_BEHALF_OPEN)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "privat_status_unbekannt"
    assert _objects(env) == 0
    assert not _plaintext_on_disk(env)


def test_unresolvable_agent_scope_stores_nothing(env):
    r = _post(env, {"X-API-KEY": OPEN_KEY}, grant_scope="cloud-session-x:zz")
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "privat_status_unbekannt"
    assert _objects(env) == 0


@pytest.mark.parametrize("extra", [
    {"storage_mode": "external", "external_uri": "https://example.org/x.txt"},
    {"storage_mode": "reference", "reference_path": "/srv/x.txt"},
    {"hls_result": "true", "reference_id": "1"},
    {"owner_email": OPEN_PERSON},
])
def test_ways_that_cannot_be_encrypted_are_refused(env, extra):
    r = _post(env, ON_BEHALF_PRIVATE, **extra)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "privat_konto_unverschluesselt"
    assert _objects(env) == 0


def test_owner_email_of_private_person_is_refused(env):
    r = _post(env, {"X-API-KEY": PUBLIC_DEFAULT_TEST}, owner_email=PRIVATE_PERSON)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "privat_konto_unverschluesselt"
    assert _objects(env) == 0


def test_upload_ticket_of_private_person_is_encrypted(env):
    r = env.c.post("/storage/upload-ticket", headers=ON_BEHALF_PRIVATE, params={"filename": "tagebuch.txt"})
    assert r.status_code == 200, r.text
    path = "/storage/upload-ticket/" + r.json()["token"]
    r2 = env.c.put(path, content=PAYLOAD)
    assert r2.status_code == 200, r2.text
    assert r2.json()["encrypted"] is True
    assert not _plaintext_on_disk(env)


def test_upload_ticket_unknown_status_issues_no_ticket(env):
    env.state.down = True
    r = env.c.post("/storage/upload-ticket", headers=ON_BEHALF_OPEN, params={"filename": "tagebuch.txt"})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "privat_status_unbekannt"


def test_upload_chunk_of_private_person_is_encrypted(env):
    body = base64.b64encode(PAYLOAD).decode()
    half = len(body) // 2
    params = {"upload_id": "u-6701", "total_chunks": 2, "filename": "tagebuch.txt"}
    r = env.c.post("/storage/upload-chunk", headers=ON_BEHALF_PRIVATE, params={**params, "index": 0}, content=body[:half])
    assert r.status_code == 200 and r.json()["complete"] is False, r.text
    r = env.c.post("/storage/upload-chunk", headers=ON_BEHALF_PRIVATE, params={**params, "index": 1}, content=body[half:])
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert not _plaintext_on_disk(env)


def test_fetch_for_private_person_is_refused(env):
    r = env.c.post("/storage/fetch", headers=ON_BEHALF_PRIVATE, json={"url": "https://example.org/x.txt"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "privat_konto_unverschluesselt"
    assert _objects(env) == 0


def test_replacing_bytes_of_plain_object_of_private_person_is_refused(env):
    env.state.schalter = False  # stored before the account turned private
    oid = _post(env, {"X-API-KEY": OWNER_KEY}).json()["id"]
    env.state.schalter = True
    r = env.c.put(f"/storage/files/{oid}", headers={"X-API-KEY": OWNER_KEY},
                  files={"file": ("tagebuch.txt", b"neu" * 100, "text/plain")})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "privat_konto_unverschluesselt"
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    r = env.c.post(f"/storage/objects/{oid}/replace-image", headers={"X-API-KEY": OWNER_KEY},
                   files={"file": ("bild.png", png, "image/png")})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "privat_konto_unverschluesselt"


# --- PUT /storage/upload-stream: encrypted while it arrives -----------------

BIG = bytes(range(256)) * 900  # 230 400 bytes: four segments of 64 KiB, the last one short


def _stream(env, headers, body=BIG, **params):
    return env.c.put("/storage/upload-stream", headers=headers,
                     params={"filename": "sendung.wav", **params}, content=body)


def _bytes_on_disk_contain(env, needle: bytes) -> bool:
    return any(p.is_file() and needle in p.read_bytes() for p in env.root.rglob("*"))


def test_stream_of_private_person_is_encrypted_while_it_arrives(env):
    r = _stream(env, ON_BEHALF_PRIVATE)
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert not _bytes_on_disk_contain(env, BIG[1000:1064])
    assert not list(env.root.rglob("*.part")), "spool file left behind"
    oid = r.json()["id"]
    # the service that streamed it gets no bytes back (#4515) ...
    r2 = env.c.get(f"/storage/media/{oid}", headers=ON_BEHALF_PRIVATE)
    assert r2.status_code == 403
    assert r2.json()["detail"]["code"] == "encrypted_on_behalf_denied"
    # ... the owner does, byte for byte, also a range across a segment border
    r3 = env.c.get(f"/storage/media/{oid}", headers={"X-API-KEY": OWNER_KEY})
    assert r3.status_code == 200 and r3.content == BIG
    r4 = env.c.get(f"/storage/media/{oid}", headers={"X-API-KEY": OWNER_KEY, "Range": "bytes=65530-65545"})
    assert r4.status_code == 206 and r4.content == BIG[65530:65546]


def test_stream_with_private_agent_scope_is_encrypted(env):
    r = _stream(env, {"X-API-KEY": OPEN_KEY}, grant_scope=f"cloud-session:{PRIVATE_AGENT}")
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True
    assert ("agent", PRIVATE_AGENT) in env.asked


def test_stream_of_open_account_stays_plain(env):
    r = _stream(env, ON_BEHALF_OPEN)
    assert r.status_code == 200, r.text
    assert not r.json().get("encrypted")


def test_stream_unknown_status_reads_and_stores_nothing(env):
    env.state.down = True
    r = _stream(env, ON_BEHALF_OPEN)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "privat_status_unbekannt"
    assert _objects(env) == 0
    assert not _bytes_on_disk_contain(env, BIG[1000:1064])


def test_stream_checksum_mismatch_leaves_no_ciphertext(env):
    r = _stream(env, {**ON_BEHALF_PRIVATE, "X-Content-SHA256": "0" * 64})
    assert r.status_code == 422, r.text
    assert _objects(env) == 0
    assert not [p for p in env.root.rglob("*") if p.is_file()], "nothing may stay on disk"


def test_stream_exactly_one_segment_and_one_byte(env):
    from storage.encryption import SEGMENT_SIZE
    for body in (BIG[:SEGMENT_SIZE], b"x"):
        r = _stream(env, ON_BEHALF_PRIVATE, body=body)
        assert r.status_code == 200, r.text
        assert r.json()["encrypted"] is True
        r2 = env.c.get(f"/storage/media/{r.json()['id']}", headers={"X-API-KEY": OWNER_KEY})
        assert r2.status_code == 200 and r2.content == body
