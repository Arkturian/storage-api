"""#5290: no empty or half-written previews.

A variant was written straight to its final path; a second request during the
write saw the file (`exists()`), still empty, and got 200 with 0 bytes, which
Safari then kept for an hour. Now a cache file is built beside the target and
moved into place, and an empty cache file is never served. Real REST route,
no credentials. Gegenprobe: the first two tests are red on 9965273.
"""
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from models import Base, StorageObject, User  # noqa: E402

PARAMS = {"format": "webp", "variant": "large"}


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), (30, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage import routes as R
    from storage.service import generic_storage

    up = tmp_path / "up"
    media = up / "media" / "arkturian"
    media.mkdir(parents=True)
    for attr, sub in (("upload_root", ""), ("media_dir", "media"), ("thumbnails_dir", "thumbnails"),
                      ("webview_dir", "webview")):
        p = up / sub if sub else up
        p.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(generic_storage, attr, p)

    eng = create_engine(f"sqlite:///{tmp_path/'t.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    import database
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=eng))
    S = sessionmaker(bind=eng)
    s = S()
    owner = User(email="o@x", display_name="o", password_hash="", api_key="ko", trust_level="user", device_ids=[])
    s.add(owner); s.commit()
    data = _png()
    key = f"u{owner.id}_bild.png"
    (media / key).write_bytes(data)
    o = StorageObject(object_key=key, tenant_id="arkturian", owner_user_id=owner.id, is_public=True,
                      original_filename="bild.png", mime_type="image/png", file_size_bytes=len(data),
                      file_url=f"/uploads/storage/media/arkturian/{key}", metadata_json={})
    s.add(o); s.commit()
    oid, uid = o.id, owner.id
    s.close()

    from auth import get_current_user, get_current_user_optional
    from database import get_db

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    app = FastAPI()
    app.include_router(R.router, prefix="/storage")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_optional] = lambda: SimpleNamespace(id=uid, email="o@x", trust_level="user")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid, email="o@x", trust_level="user")
    yield SimpleNamespace(c=TestClient(app, raise_server_exceptions=False), oid=oid, webview=up / "webview")


def _get(env):
    return env.c.get(f"/storage/media/{env.oid}", params=PARAMS)


def _cache_files(env):
    return [p for p in env.webview.rglob("*") if p.is_file()]


def test_second_request_during_the_build_gets_the_full_image(env, monkeypatch):
    # While the first request is saving its variant, a second one for the same
    # URL arrives (Mac and iPhone open at once). Simulated deterministically:
    # the file is created empty, as Pillow does when it opens its target, and
    # the second request runs right then.
    from PIL import Image

    real_save = Image.Image.save
    seen = {}

    def slow_save(self, fp, *a, **kw):
        if "inner" not in seen and isinstance(fp, (str, Path)):
            Path(fp).write_bytes(b"")
            seen["inner"] = _get(env)
        return real_save(self, fp, *a, **kw)

    monkeypatch.setattr(Image.Image, "save", slow_save)
    outer = _get(env)
    inner = seen["inner"]
    assert outer.status_code == 200 and len(outer.content) > 0
    assert inner.status_code == 200 and len(inner.content) > 0, len(inner.content)
    assert inner.content[:4] == b"RIFF"  # a whole webp, not an empty answer


def test_empty_cache_file_is_rebuilt_not_served(env):
    first = _get(env)
    assert first.status_code == 200 and first.content
    files = _cache_files(env)
    assert len(files) == 1
    files[0].write_bytes(b"")          # an empty leftover from before the fix
    again = _get(env)
    assert again.status_code == 200 and again.content == first.content


def test_failed_build_leaves_no_temp_file(env, monkeypatch):
    from PIL import Image

    def broken_save(self, fp, *a, **kw):
        Path(fp).write_bytes(b"halb")
        raise OSError("disk full")

    monkeypatch.setattr(Image.Image, "save", broken_save)
    r = _get(env)
    assert r.status_code == 500 and r.json()["detail"]["code"] == "derivative_failed"
    assert _cache_files(env) == []


def test_cache_files_ready_and_atomic_target(tmp_path):
    from storage import cache_files

    target = tmp_path / "v" / "x.webp"
    assert not cache_files.ready(target)
    with cache_files.atomic_target(target) as tmp:
        assert tmp.parent == target.parent and tmp.suffix == ".webp" and tmp.name.startswith(".tmp-")
        assert not target.exists()
        tmp.write_bytes(b"data")
    assert target.read_bytes() == b"data" and cache_files.ready(target)
    with pytest.raises(OSError):
        with cache_files.atomic_target(target) as tmp:
            pass                          # nothing written: never an empty cache file
    assert target.read_bytes() == b"data"
    target.write_bytes(b"")
    assert not cache_files.ready(target) and not target.exists()
