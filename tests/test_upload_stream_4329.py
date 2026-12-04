"""#4329 (Projekt 32, KI-Schnitt für Radiosendungen): PUT /storage/upload-stream.

Two hours of radio as WAV are 1.4 to 2.1 GB. Every other upload path holds the
whole body in memory and stops at 500 MiB. This path streams the body to disk,
hashes it on the way, stores it private and answers a defined 413 when it is
too large. story-api uses it with its project-uploader key (scope story:radio).
"""
import hashlib
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from config import settings  # noqa: E402
from tests.test_route_profiles_3631 import CANVAS, INGEST, PROJECT, _count, env  # noqa: E402,F401

H = {"X-API-KEY": PROJECT}
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(range(256)) * 64  # ~16 KiB, sniffable as WAV


def _put(c, body=WAV, headers=None, **params):
    params = {"filename": "sendung.wav", "context": "radioschnitt", "grant_scope": CANVAS, **params}
    params = {k: v for k, v in params.items() if v is not None}
    return c.put("/storage/upload-stream", params=params, headers={**H, **(headers or {})}, content=body)


def _row(eng, oid):
    with eng.connect() as conn:
        return conn.execute(text(
            "SELECT o.is_public, u.email, o.metadata_json, o.checksum, o.file_size_bytes, o.object_key, o.tenant_id "
            "FROM storage_objects o JOIN users u ON u.id=o.owner_user_id WHERE o.id=:i"), {"i": oid}).one()


def _objects(eng):
    return _count(eng, "SELECT count(*) FROM storage_objects")


def _leftovers():
    from storage.service import generic_storage
    return list(Path(generic_storage.media_dir).rglob(".incoming-*"))


def test_private_streamed_upload_with_checksum_and_signature(env):
    c, _, eng = env
    sha = hashlib.sha256(WAV).hexdigest()
    r = _put(c, headers={"X-Content-SHA256": sha})
    assert r.status_code == 200, r.text
    body = r.json()
    oid = body["id"]
    assert body["grant_scope"] == CANVAS and body["is_public"] is False
    is_public, email, md, checksum, size, key, tenant = _row(eng, oid)
    assert not is_public and email == "project-uploader.david@api" and '"private_media": true' in md
    assert checksum == sha and size == len(WAV)
    from storage.service import generic_storage
    assert generic_storage.absolute_path_for_key(key, tenant).read_bytes() == WAV
    assert _count(eng, "SELECT scope FROM media_grants WHERE object_id=:o", o=oid) == CANVAS
    assert _leftovers() == []

    # Not readable without a signature, readable with one (story-api signed_source).
    assert c.get(f"/storage/media/{oid}").status_code in (401, 403)
    s = c.post("/storage/sign", headers=H, json={"tenant": "david", "scope": CANVAS, "ids": [oid], "ttl": 300})
    assert s.status_code == 200, s.text
    item = s.json()["items"][0]
    assert item["signed"] is True
    u = urlsplit(item["url"])
    got = c.get(u.path + "?" + u.query)
    assert got.status_code == 200 and got.content == WAV


def test_checksum_mismatch_stores_nothing(env):
    c, _, eng = env
    before = _objects(eng)
    r = _put(c, headers={"X-Content-SHA256": "0" * 64})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "checksum_mismatch"
    assert r.json()["detail"]["sha256"] == hashlib.sha256(WAV).hexdigest()
    assert _objects(eng) == before and _leftovers() == []


def test_malformed_checksum_header_is_refused(env):
    c, _, eng = env
    r = _put(c, headers={"X-Content-SHA256": "abc"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_checksum"


def test_too_large_by_content_length_is_413_before_reading(env, monkeypatch):
    c, _, eng = env
    monkeypatch.setattr(settings, "STREAM_MAX_FILE_SIZE", 1000)
    before = _objects(eng)
    r = _put(c)
    assert r.status_code == 413
    assert r.json()["detail"] == {"error": "file larger than 1000 bytes", "code": "upload_too_large", "max_bytes": 1000}
    assert _objects(eng) == before and _leftovers() == []


def test_too_large_without_content_length_is_413_while_streaming(env, monkeypatch):
    c, _, eng = env
    monkeypatch.setattr(settings, "STREAM_MAX_FILE_SIZE", 5000)
    before = _objects(eng)

    def chunks():  # chunked transfer, no Content-Length
        for _ in range(10):
            yield b"x" * 1000

    r = _put(c, body=chunks())
    assert r.status_code == 413 and r.json()["detail"]["code"] == "upload_too_large"
    assert _objects(eng) == before and _leftovers() == []


def test_body_is_never_read_whole(env, monkeypatch):
    """Bounded memory: the route reads request.stream(), never request.body()."""
    from starlette.requests import Request

    async def _no_body(self):
        raise AssertionError("upload-stream must not read the whole body")

    monkeypatch.setattr(Request, "body", _no_body)
    c, _, eng = env

    def chunks():
        for _ in range(64):
            yield b"y" * 65536  # 4 MiB in 64 KiB pieces

    r = _put(c, body=chunks(), filename="lang.bin")
    assert r.status_code == 200, r.text
    assert _row(eng, r.json()["id"])[4] == 64 * 65536


def test_empty_body_is_refused(env):
    c, _, eng = env
    r = _put(c, body=b"")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "empty_upload"


def test_without_key_is_401(env):
    c, _, eng = env
    r = c.put("/storage/upload-stream", params={"filename": "a.wav"}, content=WAV)
    assert r.status_code == 401


def test_project_uploader_binds_only_its_own_scope(env):
    c, _, eng = env
    before = _objects(eng)
    # content-post: is refused for every key since 6924/I5 (scope_reserved);
    # a person's scope is what this profile itself must refuse.
    r = _put(c, grant_scope="cloud-user:5")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "ingest_upload_refused"
    r = _put(c, grant_scope="content-post:1")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "scope_reserved"
    assert _objects(eng) == before


def test_other_profiles_cannot_stream(env):
    c, _, eng = env
    r = c.put("/storage/upload-stream", params={"filename": "a.wav"}, headers={"X-API-KEY": INGEST}, content=WAV)
    assert r.status_code == 403


def test_filename_is_required(env):
    c, _, eng = env
    r = c.put("/storage/upload-stream", headers=H, content=WAV)
    assert r.status_code == 422


@pytest.mark.parametrize("field", ["is_public", "private"])
def test_visibility_cannot_be_chosen(env, field):
    """Extra query fields are ignored; the object is always private."""
    c, _, eng = env
    r = _put(c, **{field: "true" if field == "is_public" else "false"})
    assert r.status_code == 200, r.text
    is_public, _, md, *_ = _row(eng, r.json()["id"])
    assert not is_public and '"private_media": true' in md


def test_ttl_hours_sets_expiry_and_is_bounded(env):
    c, _, eng = env
    r = _put(c, ttl_hours=2)
    assert r.status_code == 200, r.text
    assert _count(eng, "SELECT expires_at IS NOT NULL FROM storage_objects WHERE id=:i", i=r.json()["id"]) == 1
    assert _put(c, ttl_hours=0).status_code == 422
    assert _put(c, ttl_hours=721).status_code == 422
