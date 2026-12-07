"""#5429: a size limit shrinks, it never enlarges.

`variant=large` (or medium, thumbnail, width alone) used to scale a 120x40
screenshot up to 1920x640; the portal then showed it blown up and blurry.
Real REST route, no credentials. Gegenprobe: the small-image tests are red on
c117430. Also covers scripts/purge_upscaled_variants.py.
"""
import io
import sqlite3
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


def _png(w, h) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _size(content: bytes):
    from PIL import Image
    with Image.open(io.BytesIO(content)) as im:
        return im.size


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
    ids = {}
    for name, (w, h) in (("klein", (120, 40)), ("hoch", (30, 90)), ("gross", (3000, 1000))):
        data = _png(w, h)
        key = f"u{owner.id}_{name}.png"
        (media / key).write_bytes(data)
        o = StorageObject(object_key=key, tenant_id="arkturian", owner_user_id=owner.id, is_public=True,
                          original_filename=f"{name}.png", mime_type="image/png", file_size_bytes=len(data),
                          width=w, height=h, file_url=f"/uploads/storage/media/arkturian/{key}", metadata_json={})
        s.add(o); s.commit()
        ids[name] = o.id
    uid = owner.id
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
    yield SimpleNamespace(c=TestClient(app, raise_server_exceptions=False), ids=ids, up=up, db=tmp_path / "t.db")


def _get(env, name, **params):
    r = env.c.get(f"/storage/media/{env.ids[name]}", params=params)
    assert r.status_code == 200, (r.status_code, r.text[:200])
    return _size(r.content)


@pytest.mark.parametrize("params", [
    {"format": "webp", "variant": "large"},
    {"variant": "medium"},
    {"variant": "thumbnail"},
    {"width": "800"},
    {"format": "jpg", "width": "1920"},
])
def test_small_image_is_not_enlarged(env, params):
    assert _get(env, "klein", **params) == (120, 40)


def test_small_portrait_is_not_enlarged(env):
    assert _get(env, "hoch", format="webp", variant="large") == (30, 90)


def test_large_image_still_shrinks(env):
    assert _get(env, "gross", format="webp", variant="large") == (1920, 640)
    assert _get(env, "gross", variant="thumbnail") == (320, 106)


def test_explicit_box_is_unchanged(env):
    # width AND height together name a target box; that stays as it was.
    assert _get(env, "klein", width="240", height="80") == (240, 80)


def test_purge_removes_only_enlarged_variants(env):
    from scripts import purge_upscaled_variants as P

    tenant = env.up / "webview" / "arkturian"
    tenant.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    Image.new("RGB", (1920, 640)).save(tenant / "web_u1_klein_1920e_q90.webp", format="WEBP")    # enlarged
    Image.new("RGB", (120, 40)).save(tenant / "web_u1_klein_320e_q90.webp", format="WEBP")       # fine
    Image.new("RGB", (1920, 640)).save(tenant / "web_u1_gross_1920e_q90.webp", format="WEBP")    # fine
    Image.new("RGB", (50, 50)).save(tenant / "web_u9_fremd_1920e_q90.webp", format="WEBP")       # unknown object

    assert P.main(["--db", str(env.db), "--upload-dir", str(env.up)]) == 0
    assert (tenant / "web_u1_klein_1920e_q90.webp").exists()          # dry run deletes nothing
    assert P.main(["--db", str(env.db), "--upload-dir", str(env.up), "--apply"]) == 0
    left = sorted(p.name for p in tenant.iterdir())
    assert left == ["web_u1_gross_1920e_q90.webp", "web_u1_klein_320e_q90.webp", "web_u9_fremd_1920e_q90.webp"]
