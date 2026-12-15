"""#6934: a replaced video always got an HLS stream, even if it had none before.
`hls=false` leaves it out; the safety check stays. Real REST path, real video;
only the two task queues are replaced by lists.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storage import transcoding_helper as T  # noqa: E402
from test_safety_pending_6777 import _anonym, _obj, _set, _upload, env, queued  # noqa: E402,F401

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")


def _video(tmp_path, color):
    out = tmp_path / f"{color}.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={color}:s=160x90:d=2:r=10",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)], check=True)
    return out.read_bytes()


@pytest.fixture
def streams(monkeypatch):
    calls = []
    monkeypatch.setattr(T.TranscodingHelper, "is_enabled", staticmethod(lambda: True))
    monkeypatch.setattr(T, "enqueue_transcoding", lambda oid, source=None: calls.append(oid) or True)
    return calls


@pytest.fixture
def film(env, queued, streams, tmp_path):  # noqa: F811
    """A public video without a stream, as a ticket upload leaves it."""
    old = _video(tmp_path, "red")
    oid = _upload(env, data=old, name="film.mp4", mime="video/mp4", public=True)["id"]
    _set(env, oid, mime_type="video/mp4", hls_url=None, transcoding_status=None)
    queued.clear()
    streams.clear()
    return oid, old, _video(tmp_path, "blue")


def _put(env, oid, data, **form):  # noqa: F811
    return env.c.put(f"/storage/files/{oid}", files={"file": ("film.mp4", data, "video/mp4")}, data=form)


def test_without_stream_but_checked(env, queued, streams, film):  # noqa: F811
    oid, _, new = film
    r = _put(env, oid, new, hls="false")
    assert r.status_code == 200, r.text
    assert streams == []
    assert queued == [("process_video_analysis", oid)]
    blocked = _anonym(env, oid)
    assert (blocked.status_code, blocked.json()["detail"]["code"]) == (451, "safety_pending")
    _set(env, oid, ai_safety_status="completed", ai_safety_rating="safe")
    assert _anonym(env, oid).content == new


@pytest.mark.parametrize("form", [{}, {"hls": "true"}])
def test_default_still_builds_one(env, queued, streams, film, form):  # noqa: F811
    oid, _, new = film
    assert _put(env, oid, new, **form).status_code == 200
    assert streams == [oid]
    assert queued == [("process_video_analysis", oid)]


@pytest.mark.parametrize("state", [
    {"hls_url": "https://x/master.m3u8", "transcoding_status": "completed"},
    {"transcoding_status": "queued"}, {"transcoding_status": "processing"}, "folder", "old folder"])
def test_existing_stream_refuses_before_writing(env, queued, streams, film, state, tmp_path, monkeypatch):  # noqa: F811
    oid, old, new = film
    if isinstance(state, dict):
        _set(env, oid, **state)
    else:
        monkeypatch.setattr(T.settings, "STORAGE_UPLOAD_DIR", str(tmp_path / "up"))
        obj = _obj(env, oid)
        name = T.hls_dir_name(obj) if state == "folder" else Path(obj.object_key).stem
        folder = tmp_path / "up" / "media" / obj.tenant_id / name
        folder.mkdir(parents=True)
        (folder / "master.m3u8").write_text("#EXTM3U")
    r = _put(env, oid, new, hls="false")
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "hls_vorhanden")
    assert (streams, queued) == ([], [])
    assert _anonym(env, oid).content == old


def test_failed_transcoding_is_no_stream(env, queued, streams, film):  # noqa: F811
    oid, _, new = film
    _set(env, oid, transcoding_status="failed")
    assert _put(env, oid, new, hls="false").status_code == 200
    assert streams == []
