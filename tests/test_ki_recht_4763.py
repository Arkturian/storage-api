"""#4763: paid AI analysis on request of a gateway caller needs the right.

A request narrowed by X-Grant-Scope-Restrict (a gateway caller that is not
the superadmin) that asks for ai_mode vision/full, analyze=true or an explicit
analysis gets 403 ki_analyse_recht_fehlt unless the gateway key (flagged
may_assert_scope) or the master key sends X-Caller-Ki-Analyse: 1. none and
safety stay free; requests without the restriction are judged as before.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import TenantAPIKey, User  # noqa: E402

GATEWAY = "k-gateway-4763"
PLAIN = "k-plain-4763"
MASTER = "k-master-4763-long-enough"
RESTRICT = {"X-Grant-Scope-Restrict": "cloud-session:Neuling"}
RECHT = {"X-Caller-Ki-Analyse": "1"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from config import settings
    from storage import service
    from storage.service import generic_storage

    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media").mkdir(parents=True)
    monkeypatch.setattr(settings, "API_KEY", MASTER)
    calls = []

    async def _enqueue(obj, db=None, skip_ai_safety=False, ai_mode="full"):
        calls.append(ai_mode)

    monkeypatch.setattr(service, "enqueue_ai_safety_and_transcoding", _enqueue)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add(User(email="system@api", display_name="s", password_hash="", api_key=None, trust_level="user", device_ids=[]))
    s.add(User(email="plain@example.org", display_name="p", password_hash="", api_key=None, trust_level="user", device_ids=[]))
    s.commit()
    s.add_all([
        TenantAPIKey(api_key=GATEWAY, tenant_id="arkturian", label="mcp-gateway", is_active=True,
                     acts_as_email="system@api", may_assert_scope=True),
        TenantAPIKey(api_key=PLAIN, tenant_id="arkturian", label="plain service", is_active=True,
                     acts_as_email="plain@example.org", may_assert_scope=False),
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
        yield TestClient(main.app, raise_server_exceptions=False), eng, calls
    finally:
        main.app.dependency_overrides.clear()


def _upload(c, key, headers=None, ai_mode="none", name="a.bin"):
    return c.post("/storage/upload", headers={"X-API-KEY": key, **(headers or {})},
                  data={"context": "t", "private": "true", "reuse_existing": "false", "ai_mode": ai_mode},
                  files={"file": (name, b"payload-4763-" + name.encode(), "application/octet-stream")})


def _count(eng):
    with eng.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM storage_objects")).scalar()


def _code(r):
    d = r.json().get("detail")
    return d.get("code") if isinstance(d, dict) else None


@pytest.mark.parametrize("mode", ["vision", "full", "unbekannt"])
def test_narrowed_upload_without_right_is_refused_and_stores_nothing(env, mode):
    c, eng, calls = env
    r = _upload(c, GATEWAY, RESTRICT, ai_mode=mode)
    assert r.status_code == 403, r.text
    assert _code(r) == "ki_analyse_recht_fehlt"
    assert _count(eng) == 0 and calls == []


def test_none_needs_no_right(env):
    c, _, calls = env
    r = _upload(c, GATEWAY, RESTRICT, ai_mode="none", name="none.bin")
    assert r.status_code == 200, r.text


def test_safety_needs_the_right_too(env):
    """M2 (Cloud-Security): safety is safety-only for images alone; video,
    audio and text run the full analysis, so safety costs like the rest."""
    c, eng, calls = env
    r = _upload(c, GATEWAY, RESTRICT, ai_mode="safety", name="safety.bin")
    assert r.status_code == 403, r.text
    assert _count(eng) == 0 and calls == []


def test_legacy_analyze_flag_needs_the_right(env):
    c, eng, _ = env
    r = c.post("/storage/upload", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               data={"context": "t", "private": "true", "reuse_existing": "false", "analyze": "true"},
               files={"file": ("legacy.bin", b"payload-4763-legacy", "application/octet-stream")})
    assert r.status_code == 403, r.text
    assert _count(eng) == 0


def test_right_from_gateway_key_lets_vision_through(env):
    c, _, calls = env
    r = _upload(c, GATEWAY, {**RESTRICT, **RECHT}, ai_mode="vision")
    assert r.status_code == 200, r.text
    assert calls == ["vision"]


def test_right_header_from_a_key_without_may_assert_scope_is_not_believed(env):
    c, _, calls = env
    r = _upload(c, PLAIN, {**RESTRICT, **RECHT}, ai_mode="vision")
    assert r.status_code == 403, r.text
    assert calls == []


def test_right_header_from_master_key_is_believed(env):
    c, _, calls = env
    r = _upload(c, MASTER, {**RESTRICT, **RECHT}, ai_mode="full")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("value", ["0", "true", "yes", ""])
def test_only_the_value_1_counts(env, value):
    c, _, _ = env
    r = _upload(c, GATEWAY, {**RESTRICT, "X-Caller-Ki-Analyse": value}, ai_mode="vision")
    assert r.status_code == 403, r.text


def test_unnarrowed_service_key_is_judged_as_before(env):
    c, _, calls = env
    r = _upload(c, PLAIN, None, ai_mode="vision")
    assert r.status_code == 200, r.text
    assert calls == ["vision"]


def test_upload_ticket_refuses_at_creation(env):
    c, _, _ = env
    r = c.post("/storage/upload-ticket", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               params={"filename": "t.bin", "private": "true", "ai_mode": "vision"})
    assert r.status_code == 403, r.text
    assert _code(r) == "ki_analyse_recht_fehlt"


def test_upload_ticket_with_right_carries_the_mode_to_the_put(env):
    c, _, calls = env
    r = c.post("/storage/upload-ticket", headers={"X-API-KEY": GATEWAY, **RESTRICT, **RECHT},
               params={"filename": "t.bin", "private": "true", "ai_mode": "vision"})
    assert r.status_code == 200, r.text
    put = c.put(f"/storage/upload-ticket/{r.json()['token']}", content=b"ticket-bytes-4763")
    assert put.status_code == 200, put.text
    assert calls == ["vision"]


def test_upload_ticket_none_needs_no_right(env):
    c, _, _ = env
    r = c.post("/storage/upload-ticket", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               params={"filename": "t.bin", "private": "true"})
    assert r.status_code == 200, r.text


def test_upload_chunk_refuses_paid_mode(env):
    import base64
    c, eng, _ = env
    r = c.post("/storage/upload-chunk", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               params={"upload_id": "u4763", "index": 0, "total_chunks": 1, "filename": "c.bin",
                       "private": "true", "ai_mode": "full"},
               content=base64.b64encode(b"chunk-4763"))
    assert r.status_code == 403, r.text
    assert _count(eng) == 0


def test_fetch_with_analyze_is_refused_before_any_download(env):
    c, eng, _ = env
    r = c.post("/storage/fetch", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               json={"url": "https://example.invalid/x.png", "analyze": True})
    assert r.status_code == 403, r.text
    assert _code(r) == "ki_analyse_recht_fehlt"
    assert _count(eng) == 0


def test_fetch_without_analyze_is_not_refused_by_the_right(env):
    c, _, _ = env
    r = c.post("/storage/fetch", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               json={"url": "https://example.invalid/x.png", "analyze": False})
    assert _code(r) != "ki_analyse_recht_fehlt"


def _own_object(c):
    r = c.post("/storage/upload", headers={"X-API-KEY": GATEWAY, **RESTRICT},
               data={"context": "t", "private": "true", "reuse_existing": "false",
                     "grant_scope": "cloud-session:Neuling"},
               files={"file": ("own.bin", b"payload-4763-own", "application/octet-stream")})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_explicit_analysis_routes_need_the_right(env):
    c, _, _ = env
    oid = _own_object(c)
    for path in (f"/storage/objects/{oid}/analyze", f"/storage/analyze-async/{oid}"):
        r = c.post(path, headers={"X-API-KEY": GATEWAY, **RESTRICT})
        assert _code(r) == "ki_analyse_recht_fehlt", (path, r.status_code, r.text)


def test_explicit_analysis_with_right_is_not_refused_by_the_right(env, monkeypatch):
    c, _, _ = env
    oid = _own_object(c)
    import storage.routes as routes

    async def _fake(*a, **k):
        return {}

    monkeypatch.setattr(routes, "analyze_content", _fake)
    r = c.post(f"/storage/objects/{oid}/analyze", headers={"X-API-KEY": GATEWAY, **RESTRICT, **RECHT})
    assert _code(r) != "ki_analyse_recht_fehlt", r.text


def _fake_client(body=b"\x89PNG\r\n\x1a\n" + b"0" * 64):
    import httpx

    def handler(request):
        return httpx.Response(200, content=body, headers={"content-type": "image/png"})
    return lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("analyze,expected", [(False, "none"), (True, "full")])
def test_fetch_queues_analysis_only_when_asked(env, monkeypatch, analyze, expected):
    """M1 (Cloud-Security): /fetch called the enqueue without ai_mode, whose
    default is "full", so analyze=false still queued a paid analysis."""
    from storage import safe_fetch
    import storage.routes as routes

    async def _no_sync_analysis(*a, **k):
        return {}

    monkeypatch.setattr(safe_fetch, "check_url", lambda url: url)
    monkeypatch.setattr(safe_fetch, "safe_async_client", _fake_client())
    monkeypatch.setattr(routes, "analyze_content", _no_sync_analysis)
    c, _, calls = env
    r = c.post("/storage/fetch", headers={"X-API-KEY": PLAIN},
               json={"url": "https://bilder.example.org/x.png", "analyze": analyze})
    assert r.status_code == 200, r.text
    assert calls == [expected]


def test_audio_only_webm_queues_nothing_with_ai_mode_none(tmp_path, monkeypatch):
    """M2: the audio-only WebM branch enqueued the analysis without checking ai_mode."""
    import asyncio
    import types
    from types import SimpleNamespace
    from storage import service

    delays = []
    fake = types.ModuleType("tasks.ai_analysis")
    for name in ("process_safety_check_only", "process_vision_analysis_only", "process_image_analysis",
                 "process_video_analysis", "process_text_analysis"):
        setattr(fake, name, SimpleNamespace(delay=lambda *a, _n=name: delays.append(_n)))
    monkeypatch.setitem(sys.modules, "tasks.ai_analysis", fake)
    f = tmp_path / "a.webm"
    f.write_bytes(b"\x1a\x45\xdf\xa3" + b"0" * 64)
    monkeypatch.setattr(service, "_is_audio_only_webm_helper", lambda p: True)
    monkeypatch.setattr(service.generic_storage, "absolute_path_for_key", lambda key, tenant=None: f)
    monkeypatch.setenv("AI_SCRATCH_DIR", str(tmp_path / "ai"))
    for mode, expected in (("none", []), ("full", ["process_text_analysis"])):
        delays.clear()
        obj = SimpleNamespace(id=4763, mime_type="video/webm", object_key="a.webm", context="t",
                              original_filename="a.webm", encrypted=False, metadata_json={},
                              tenant_id="arkturian", storage_mode="copy", external_uri=None)
        asyncio.run(service.enqueue_ai_safety_and_transcoding(obj, db=None, ai_mode=mode))
        assert delays == expected, (mode, delays)
