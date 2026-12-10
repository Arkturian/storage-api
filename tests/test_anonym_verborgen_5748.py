"""#5748: without key and signature, storage numbers cannot be counted.

Before, an anonymous caller got 404 for a missing, tombstoned or expired
number and 403 (or 451 while the safety check ran, 401 on /objects) for a
hidden one. Now every number that is not plainly public answers 403
private_media, with the same body. The portal and the apps fetch a signature
only after a 403 (CloudV2 030454ad), so hidden objects must stay 403; Comm,
content, markdown-api and the Apple apps treat 403 and 404 alike.
Callers with a key keep the precise answers. Real REST path through main.app.
"""
import sys
from datetime import datetime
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
from models import StorageObject, TenantAPIKey, User  # noqa: E402

KEY = "k-tenant-5748"
MISSING = 999999

ROWS = {
    "public": dict(is_public=True, metadata_json={}),
    "private_media": dict(is_public=True, metadata_json={"private_media": True}),
    "not_public": dict(is_public=False, metadata_json={}),
    "pending": dict(is_public=False, metadata_json={}, ai_safety_status="pending"),
    "tombstoned": dict(is_public=True, metadata_json={}, tombstoned_at=datetime(2026, 12, 1)),
}
PRIVATE = {"detail": {"error": "This object is private", "code": "private_media"}}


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
    monkeypatch.setattr(main, "SessionLocal", S, raising=False)
    s = S()
    owner = User(email="owner-5748@example.org", display_name="o", password_hash="", api_key=None,
                 trust_level="user", device_ids=[])
    s.add(owner)
    s.commit()
    s.add(TenantAPIKey(api_key=KEY, tenant_id="arkturian", label="tenant key", is_active=True))
    ids = {}
    for i, (name, kw) in enumerate(ROWS.items()):
        o = StorageObject(object_key=f"k/{name}", original_filename=f"{name}.png", file_url=f"/u/{name}.png",
                          mime_type="image/png", file_size_bytes=10, checksum=f"c{i}", owner_user_id=owner.id,
                          tenant_id="arkturian", context="t", **kw)
        s.add(o)
        s.flush()
        ids[name] = o.id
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
        yield TestClient(main.app, raise_server_exceptions=False), ids
    finally:
        main.app.dependency_overrides.clear()


@pytest.mark.parametrize("name", ["missing", "private_media", "not_public", "pending", "tombstoned"])
def test_anonymous_get_media_answers_the_same_for_hidden_and_missing(env, name):
    c, ids = env
    oid = MISSING if name == "missing" else ids[name]
    r = c.get(f"/storage/media/{oid}")
    assert r.status_code == 403, (name, r.status_code, r.text)
    assert r.json() == PRIVATE


@pytest.mark.parametrize("name", ["missing", "private_media", "not_public", "tombstoned"])
def test_anonymous_head_media_answers_403(env, name):
    c, ids = env
    oid = MISSING if name == "missing" else ids[name]
    assert c.head(f"/storage/media/{oid}").status_code == 403


@pytest.mark.parametrize("name", ["missing", "not_public"])
def test_anonymous_metadata_and_trim_bounds_answer_403(env, name):
    c, ids = env
    oid = MISSING if name == "missing" else ids[name]
    for path in (f"/storage/objects/{oid}", f"/storage/media/{oid}/trim-bounds", f"/storage/media/{oid}/focal"):
        r = c.get(path)
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert r.json() == PRIVATE


def test_public_object_stays_readable_anonymously(env):
    c, ids = env
    r = c.get(f"/storage/objects/{ids['public']}")
    assert r.status_code == 200, r.text


def test_a_key_keeps_the_precise_answer(env):
    c, _ids = env
    assert c.get(f"/storage/media/{MISSING}", headers={"X-API-KEY": KEY}).status_code == 404
    assert c.head(f"/storage/media/{MISSING}", headers={"X-API-KEY": KEY}).status_code == 404


def test_a_wrong_signature_still_answers_invalid_signature(env):
    c, _ids = env
    r = c.get(f"/storage/media/{MISSING}?exp=1&kid=k1&sig=x")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "invalid_signature"
