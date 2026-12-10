"""#5611: the collection pdf-themes is written only by its writer key.

What lies in pdf-themes changes how an instance's PDFs look to the outside, so
only a key of the profile pdf-themes-schreiber writes it (the MCP gateway gives
that key only to callers with storage:pdf-themes:schreiben). Every other key,
the master key included, gets 403 collection_reserved on every write path.
markdown-api lists and reads the collection with a pdf-themes-leser key.
Real REST path through main.app.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import auth  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import StorageObject, Tenant, TenantAPIKey, User  # noqa: E402

MASTER = "k-master-5611-xxxxxxxxxxxxxxxx"
PLAIN = "k-plain-5611"
WRITER = "k-pdf-writer-5611"
READER = "k-pdf-reader-5611"
FOREIGN_READER = "k-pdf-reader-other-5611"
THEMES = "pdf-themes"
CSS = b"body { font-family: serif; }\n"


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
    monkeypatch.setattr(config.settings, "API_KEY", MASTER)
    monkeypatch.setattr(auth.settings, "API_KEY", MASTER)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add_all([Tenant(id="arkturian", display_name="a"), Tenant(id="cerne", display_name="c")])
    s.add(User(email="system@api", display_name="s", password_hash="", api_key=None, trust_level="admin", device_ids=[]))
    s.add(User(email="plain@example.org", display_name="p", password_hash="", api_key=PLAIN, trust_level="user",
               device_ids=[]))
    s.commit()
    s.add_all([
        TenantAPIKey(api_key=PLAIN, tenant_id="arkturian", label="plain", is_active=True),
        TenantAPIKey(api_key=WRITER, tenant_id="arkturian", label="gateway themes", is_active=True,
                     route_profile="pdf-themes-schreiber"),
        TenantAPIKey(api_key=READER, tenant_id="arkturian", label="markdown-api", is_active=True,
                     route_profile="pdf-themes-leser"),
        TenantAPIKey(api_key=FOREIGN_READER, tenant_id="cerne", label="markdown-api cerne", is_active=True,
                     route_profile="pdf-themes-leser"),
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
        yield TestClient(main.app, raise_server_exceptions=False), S
    finally:
        main.app.dependency_overrides.clear()


def _h(key):
    return {"X-API-KEY": key}


def _upload(c, key, name="theme.css", **fields):
    data = {"collection_id": THEMES, "private": "true", "is_public": "false", "reuse_existing": "false",
            "ai_mode": "none", **fields}
    return c.post("/storage/upload", headers=_h(key), data=data, files={"file": (name, CSS, "text/css")})


def _code(r):
    try:
        d = r.json().get("detail")
    except ValueError:
        return None
    return d.get("code") if isinstance(d, dict) else None


def _plain_object(S, collection=None):
    s = S()
    try:
        owner = s.query(User).filter(User.email == "plain@example.org").first()
        o = StorageObject(object_key="k/plain", original_filename="plain.png", file_url="/u/plain.png",
                          mime_type="image/png", file_size_bytes=10, checksum="cplain", is_public=False,
                          owner_user_id=owner.id, tenant_id="arkturian", context="t", collection_id=collection,
                          metadata_json={"private_media": True})
        s.add(o)
        s.commit()
        return o.id
    finally:
        s.close()


def _exists(S, oid):
    s = S()
    try:
        return s.query(StorageObject).filter(StorageObject.id == oid).first() is not None
    finally:
        s.close()


# ── Only the writer writes into the collection ───────────────────────────────

def test_writer_stores_a_private_theme(env):
    c, _S = env
    r = _upload(c, WRITER)
    assert r.status_code == 200, r.text
    assert r.json()["collection_id"] == THEMES


@pytest.mark.parametrize("fields", [{"collection_id": "andere"}, {"is_public": "true"}, {"ai_mode": "safety"},
                                    {"grant_scope": "cloud-session:X"}])
def test_writer_writes_nothing_else(env, fields):
    c, _S = env
    r = _upload(c, WRITER, **fields)
    assert r.status_code == 403, r.text


@pytest.mark.parametrize("key", [MASTER, PLAIN])
def test_other_keys_cannot_upload_into_the_collection(env, key):
    c, _S = env
    r = _upload(c, key)
    assert r.status_code == 403 and _code(r) == "collection_reserved", r.text


@pytest.mark.parametrize("key", [MASTER, PLAIN])
def test_other_upload_ways_are_closed_too(env, key):
    c, _S = env
    h = _h(key)
    q = {"collection_id": THEMES}
    for r in (
        c.post("/storage/upload-ticket", headers=h, params={"filename": "t.css", **q}),
        c.post("/storage/upload-chunk", headers=h, params={"upload_id": "u", "index": 0, "total_chunks": 1,
                                                          "filename": "t.css", **q}, content="Ym9keXt9"),
        c.put("/storage/upload-stream", headers=h, params={"filename": "t.css", **q}, content=CSS),
        c.post("/storage/fetch", headers=h, json={"url": "https://example.invalid/t.css", **q}),
    ):
        assert r.status_code == 403 and _code(r) == "collection_reserved", (r.request.url, r.status_code, r.text)


def test_master_cannot_change_or_delete_a_theme(env):
    c, S = env
    oid = _upload(c, WRITER).json()["id"]
    r = c.patch(f"/storage/objects/{oid}", headers=_h(MASTER), json={"title": "x"})
    assert r.status_code == 403 and _code(r) == "collection_reserved", r.text
    r = c.delete(f"/storage/objects/{oid}", headers=_h(MASTER))
    assert r.status_code == 403 and _code(r) == "collection_reserved", r.text
    assert _exists(S, oid)


def test_nobody_moves_an_object_into_the_collection(env):
    c, S = env
    oid = _plain_object(S)
    r = c.patch(f"/storage/objects/{oid}", headers=_h(PLAIN), json={"collection_id": THEMES})
    assert r.status_code == 403 and _code(r) == "collection_reserved", r.text


def test_writer_deletes_a_theme_but_nothing_else(env):
    c, S = env
    oid = _upload(c, WRITER).json()["id"]
    other = _plain_object(S)
    assert c.delete(f"/storage/objects/{other}", headers=_h(WRITER)).status_code == 403
    assert _exists(S, other)
    assert c.delete(f"/storage/objects/{oid}", headers=_h(WRITER)).status_code == 200
    assert not _exists(S, oid)


def test_bulk_delete_leaves_the_collection_alone(env):
    c, S = env
    oid = _upload(c, WRITER).json()["id"]
    r = c.post("/storage/bulk-delete", headers=_h(MASTER), json={"collection_like": "pdf"})
    assert r.status_code == 200, r.text
    assert _exists(S, oid)


# ── The reader lists and reads only the collection ───────────────────────────

def test_reader_lists_the_collection_with_checksums(env):
    c, S = env
    oid = _upload(c, WRITER).json()["id"]
    _plain_object(S)
    r = c.get("/storage/list", headers=_h(READER), params={"collection_id": THEMES})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert [i["id"] for i in items] == [oid]
    assert items[0]["checksum"] and items[0]["owner_email"] is None


@pytest.mark.parametrize("params", [{}, {"collection_id": "andere"}, {"collection_like": "pdf"}])
def test_reader_lists_nothing_else(env, params):
    c, _S = env
    r = c.get("/storage/list", headers=_h(READER), params=params)
    assert r.status_code == 403 and _code(r) == "collection_required", r.text


def test_reader_reads_private_theme_bytes_but_not_other_files(env):
    c, S = env
    oid = _upload(c, WRITER).json()["id"]
    r = c.get(f"/storage/media/{oid}", headers=_h(READER))
    assert r.status_code == 200, r.text
    assert r.content == CSS
    other = _plain_object(S)
    assert c.get(f"/storage/media/{other}", headers=_h(READER)).status_code in (403, 404)


def test_reader_of_another_tenant_sees_nothing(env):
    c, _S = env
    oid = _upload(c, WRITER).json()["id"]
    r = c.get("/storage/list", headers=_h(FOREIGN_READER), params={"collection_id": THEMES})
    assert r.status_code == 200 and r.json()["items"] == []
    assert c.get(f"/storage/media/{oid}", headers=_h(FOREIGN_READER)).status_code in (403, 404)


def test_reader_cannot_write(env):
    c, _S = env
    r = _upload(c, READER)
    assert r.status_code == 403 and _code(r) == "route_profile_denied", r.text


# ── Keys by command (bootstrap and customer run) ─────────────────────────────

@pytest.mark.parametrize("profile", ["pdf-themes-schreiber", "pdf-themes-leser"])
def test_service_keys_creates_both_profiles(env, tmp_path, profile):
    import io
    import json
    from scripts import service_keys as cli
    _c, S = env
    buf = io.StringIO()
    rc = cli.main(["create", "--profile", profile, "--tenant", "arkturian", "--label", profile,
                   "--env-file", str(tmp_path / "x.env"), "--var", "PDF_THEMES_KEY"], session_factory=S, out=buf)
    res = json.loads(buf.getvalue().splitlines()[-1])
    assert rc == 0 and res["action"] == "created" and res["key"]["profile"] == profile, res
