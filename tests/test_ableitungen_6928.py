"""#6928: PUT /storage/files/{id} changed the bytes but kept the cached preview
of the old ones; only replace-image dropped derivatives. Real REST path, real
ffmpeg, real cache folder.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import StorageObject  # noqa: E402
from test_privat_upload_6701_n1 import PUBLIC_DEFAULT_TEST, env  # noqa: E402,F401

KEY = {"X-API-KEY": PUBLIC_DEFAULT_TEST}
pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")


@pytest.fixture(autouse=True)
def own_cache(tmp_path, monkeypatch):
    """Object ids restart at 1 per test: a shared folder would mix their previews."""
    from storage.service import generic_storage as g
    for name in ("webview_dir", "thumbnails_dir"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(g, name, folder)


def _ffmpeg(tmp_path, name, *args):
    out = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, str(out)], check=True)
    return out.read_bytes()


def _video(tmp_path, color):
    return _ffmpeg(tmp_path, f"{color}.mp4", "-f", "lavfi", "-i", f"color={color}:s=160x90:d=2:r=10",
                   "-c:v", "libx264", "-pix_fmt", "yuv420p")


def _tone(tmp_path, hertz):
    return _ffmpeg(tmp_path, f"{hertz}.wav", "-f", "lavfi", "-i", f"sine=frequency={hertz}:duration=1")


def _upload(env, name, data, mime):  # noqa: F811
    env.state.schalter = False
    r = env.c.post("/storage/upload", headers=KEY, files={"file": (name, data, mime)},
                        data={"is_public": "false", "ai_mode": "none", "reuse_existing": "false"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _get(env, oid, query):  # noqa: F811
    r = env.c.get(f"/storage/media/{oid}?{query}", headers=KEY)
    assert r.status_code == 200, r.text[:300]
    return r.content


def _put(env, oid, name, data, mime):  # noqa: F811
    r = env.c.put(f"/storage/files/{oid}", headers=KEY, files={"file": (name, data, mime)})
    assert r.status_code == 200, r.text


def test_replaced_video_gets_a_new_preview(env, tmp_path):  # noqa: F811
    oid = _upload(env, "film.mp4", _video(tmp_path, "red"), "video/mp4")
    query = "variant=thumbnail&format=jpg"
    before = _get(env, oid, query)
    assert _get(env, oid, query) == before  # cached
    _put(env, oid, "film.mp4", _video(tmp_path, "blue"), "video/mp4")
    assert _get(env, oid, query) != before


def test_replaced_audio_is_converted_again(env, tmp_path):  # noqa: F811
    oid = _upload(env, "ton.wav", _tone(tmp_path, 440), "audio/wav")
    before = _get(env, oid, "format=mp3")
    _put(env, oid, "ton.wav", _tone(tmp_path, 880), "audio/wav")
    assert _get(env, oid, "format=mp3") != before


@pytest.fixture
def cache(env):  # noqa: F811
    """One object with a file of every derivative kind, and neighbours whose names only look alike."""
    from storage.cache_files import derivative_prefixes
    from storage.service import generic_storage as g
    s = env.S()
    obj = StorageObject(owner_user_id=1, tenant_id="arkturian", object_key="u1_bild.png", original_filename="bild.png",
                        mime_type="image/png", file_size_bytes=1, checksum="x", file_url="x")
    s.add(obj)
    s.commit()
    folder = g.webview_dir / "arkturian"
    folder.mkdir(parents=True, exist_ok=True)
    own = [folder / f"{p}probe" for p in derivative_prefixes(obj.id, obj.object_key)]
    others = [folder / n for n in (f"vidframe_{obj.id}1_320_q85.jpg", "web_u1_bild2_800e_q80.webp", "glb_u1_bildnis_a.glb")]
    for f in own + others:
        f.write_bytes(b"x")
    yield obj, own, others
    s.close()


def test_every_kind_goes_and_neighbours_stay(cache):
    from storage.cache_files import drop_derivatives
    obj, own, others = cache
    assert drop_derivatives(obj) == len(own)
    assert not [f for f in own if f.exists()]
    assert all(f.exists() for f in others)


def test_a_file_that_stays_is_reported(cache, monkeypatch, caplog):
    from storage import cache_files
    obj, own, _ = cache
    real = cache_files.os.unlink

    def unlink(path, *a, **k):
        if str(path) == str(own[0]):
            raise PermissionError("read-only")
        return real(path, *a, **k)

    # Only around the call: pathlib shares os.unlink, the fixture still has to clean up.
    with monkeypatch.context() as m, caplog.at_level("WARNING", logger="storage.cache_files"):
        m.setattr(cache_files.os, "unlink", unlink)
        assert cache_files.drop_derivatives(obj) == len(own) - 1
    assert own[0].name in caplog.text
