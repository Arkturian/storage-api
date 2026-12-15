"""#6777: only files that get a safety check may wait for one. A public GLB or
PDF was set to "pending", no check exists for it, and anonymous readers got 451
forever. Real REST path (PATCH, PUT, GET); the task queue is replaced by a list.
"""
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_abuse_check_3329 import _obj, _png, _upload, env  # noqa: E402,F401

GLB = b"glTF" + b"\0" * 60
PDF = b"%PDF-1.4\n%%EOF\n"
WITHOUT_CHECK = [
    ("modell.glb", GLB, "application/octet-stream"), ("modell.glb", GLB, "model/gltf-binary"),
    ("heft.pdf", PDF, "application/pdf"), ("paket.zip", b"PK\x05\x06" + b"\0" * 18, "application/zip"),
]


@pytest.fixture
def queued(env, monkeypatch, tmp_path):  # noqa: F811
    from database import get_db

    def _db():  # one session per request, as in the service: /media closes its own before streaming
        d = env.S()
        try:
            yield d
        finally:
            d.close()

    env.c.app.dependency_overrides[get_db] = _db
    calls = []
    fake = types.ModuleType("tasks.ai_analysis")
    for name in ("process_safety_check_only", "process_vision_analysis_only", "process_image_analysis",
                 "process_video_analysis", "process_text_analysis"):
        setattr(fake, name, SimpleNamespace(delay=lambda *a, _n=name: calls.append((_n, a[0]))))
    monkeypatch.setitem(sys.modules, "tasks.ai_analysis", fake)
    monkeypatch.setenv("AI_SCRATCH_DIR", str(tmp_path / "ai"))
    return calls


def _set(env, oid, **kw):  # noqa: F811
    o = _obj(env, oid)
    for k, v in kw.items():
        setattr(o, k, v)
    env.s.commit()


def _anonym(env, oid):  # noqa: F811
    env.state["user"] = False
    try:
        return env.c.get(f"/storage/media/{oid}")
    finally:
        env.state["user"] = True


def _publish(env, oid):  # noqa: F811
    r = env.c.patch(f"/storage/objects/{oid}", json={"is_public": True})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("vorher", [None, "pending"])
@pytest.mark.parametrize("name,data,mime", WITHOUT_CHECK)
def test_published_file_without_a_check_is_served(env, queued, name, data, mime, vorher):  # noqa: F811
    oid = _upload(env, data=data, name=name, mime=mime, public=False)["id"]
    _set(env, oid, mime_type=mime, ai_safety_status=vorher)
    assert _anonym(env, oid).status_code == 403
    _publish(env, oid)
    assert _obj(env, oid).ai_safety_status is None and queued == []
    assert _anonym(env, oid).status_code == 200


@pytest.mark.parametrize("name,data,mime", WITHOUT_CHECK)
def test_replaced_public_file_without_a_check_is_served(env, queued, name, data, mime):  # noqa: F811
    oid = _upload(env, data=data, name=name, mime=mime)["id"]
    r = env.c.put(f"/storage/files/{oid}", files={"file": (name, data + b"\0neu", mime)})
    assert r.status_code == 200, r.text
    assert _obj(env, oid).ai_safety_status is None
    assert _anonym(env, oid).status_code == 200


def test_pdf_uploaded_with_safety_does_not_wait_forever(env, queued):  # noqa: F811
    r = env.c.post("/storage/upload", files={"file": ("heft.pdf", PDF, "application/pdf")},
                   data={"is_public": "true", "ai_mode": "safety"})
    assert r.status_code == 200, r.text
    assert _obj(env, r.json()["id"]).ai_safety_status is None
    assert _anonym(env, r.json()["id"]).status_code == 200


# --- the gate stays as strict as before --------------------------------------------

def test_text_audio_and_active_documents_still_wait(env, queued):  # noqa: F811
    for name, data, mime in (("ton.mp3", b"ID3" + b"\0" * 64, "audio/mpeg"), ("seite.html", b"<html></html>", "text/html"),
                             ("seite.xhtml", b"<html/>", "application/xhtml+xml")):
        oid = _upload(env, data=data, name=name, mime=mime, public=False)["id"]
        _set(env, oid, mime_type=mime)
        _publish(env, oid)
        assert _obj(env, oid).ai_safety_status == "pending", mime
        assert _anonym(env, oid).status_code == 451, mime


@pytest.mark.parametrize("name", ["bild.png", "bild.glb"])
def test_image_still_waits_also_under_a_3d_name(env, queued, monkeypatch, name):  # noqa: F811
    monkeypatch.setenv("ABUSE_CHECK_ENABLED", "0")  # the older gate alone, as on an instance without the abuse check
    oid = _upload(env, name="bild.png", public=False)["id"]
    _set(env, oid, original_filename=name, mime_type="image/png")
    _publish(env, oid)
    assert _obj(env, oid).ai_safety_status == "pending"
    assert _anonym(env, oid).status_code == 451
    r = env.c.put(f"/storage/files/{oid}", files={"file": (name, _png() + b"neu", "image/png")})
    assert r.status_code == 200 and _obj(env, oid).ai_safety_status == "pending"


def test_required_verdict_still_blocks_a_file_without_a_check(env, queued):  # noqa: F811
    oid = _upload(env, data=PDF, name="heft.pdf", mime="application/pdf", public=False)["id"]
    _set(env, oid, metadata_json={"requires_safety_verdict": True})
    _publish(env, oid)
    r = _anonym(env, oid)
    assert r.status_code == 451 and r.json()["detail"]["code"] == "safety_required"


def test_unsafe_verdict_still_blocks(env, queued):  # noqa: F811
    oid = _upload(env, data=GLB, name="modell.glb", mime="application/octet-stream", public=False)["id"]
    _set(env, oid, ai_safety_status="completed", ai_safety_rating="unsafe", ai_danger_potential=10)
    _publish(env, oid)
    assert _anonym(env, oid).status_code == 451
