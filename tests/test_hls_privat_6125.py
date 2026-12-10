"""#6125: HLS of private videos only with a signed path.

nginx asks GET /storage/hls-zugang (auth_request) for every .m3u8/.ts and
serves only on 200. Before, nginx served every HLS directory unchecked, and
the endpoint did not exist. Public videos stay unsigned. A signed read of a
private video gets a signed X-HLS-URL (4 h), never the lasting unsigned path
(#3029). Real REST path through main.app.
"""
import json
import re
import sys
import time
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
from models import StorageObject, User  # noqa: E402
from storage import link_sitzung, signing  # noqa: E402

ROWS = {
    "public": dict(is_public=True, metadata_json={}),
    "not_public": dict(is_public=False, metadata_json={}),
    "private_media": dict(is_public=True, metadata_json={"private_media": True}),
    "tombstoned": dict(is_public=True, metadata_json={}, tombstoned_at=datetime(2026, 12, 1)),
    "encrypted": dict(is_public=False, metadata_json={}, encrypted=True),
}
SESSION = "sitzung-6125-abcdefgh"


def _stem(name):
    return f"20261210_120000_{name}_ab12cd34"


def _uri(name, tok=None, datei="master.m3u8", prefix="/uploads/storage"):
    sig = f"/hs/{tok}" if tok else ""
    return f"{prefix}{sig}/media/arkturian/{_stem(name)}_transcoded/{datei}"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage.service import generic_storage

    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media").mkdir(parents=True)
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", json.dumps({"k1": "s" * 40}))
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    # main imports storage.hls_zugang (#6125); on the old commit it is absent.
    if "storage.hls_zugang" in sys.modules:
        sys.modules["storage.hls_zugang"]._cache.clear()
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    monkeypatch.setattr(main, "SessionLocal", S, raising=False)
    s = S()
    owner = User(email="owner-6125@example.org", display_name="o", password_hash="", api_key=None,
                 trust_level="user", device_ids=[])
    s.add(owner)
    s.commit()
    ids = {}
    for i, (name, kw) in enumerate(ROWS.items()):
        o = StorageObject(object_key=f"{_stem(name)}.mp4", original_filename=f"{name}.mp4",
                          file_url=f"/u/{name}.mp4", mime_type="video/mp4", file_size_bytes=10,
                          checksum=f"c{i}", owner_user_id=owner.id, tenant_id="arkturian", context="t",
                          transcoding_status="completed",
                          hls_url=f"https://h.example{_uri(name)}", **kw)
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
        yield TestClient(main.app, raise_server_exceptions=False), ids, S
    finally:
        main.app.dependency_overrides.clear()


def _zugang(c, uri):
    return c.get("/storage/hls-zugang", headers={"X-Original-URI": uri}).status_code


@pytest.mark.parametrize("datei", ["master.m3u8", "720p.m3u8", "720p_000.ts"])
def test_public_video_stays_open_unsigned(env, datei):
    c, ids, _ = env
    assert _zugang(c, _uri("public", datei=datei)) == 200
    # vod host: no /uploads/storage prefix
    assert _zugang(c, _uri("public", datei=datei, prefix="")) == 200


@pytest.mark.parametrize("name", ["not_public", "private_media"])
@pytest.mark.parametrize("datei", ["master.m3u8", "480p_001.ts"])
def test_private_video_unsigned_is_refused(env, name, datei):
    c, ids, _ = env
    assert _zugang(c, _uri(name, datei=datei)) == 403
    assert _zugang(c, _uri(name, datei=datei, prefix="")) == 403


@pytest.mark.parametrize("name", ["not_public", "private_media"])
def test_private_video_with_its_own_token_is_served(env, name):
    c, ids, _ = env
    tok = signing.sign_hls(ids[name])
    for datei in ("master.m3u8", "720p.m3u8", "720p_000.ts"):
        assert _zugang(c, _uri(name, tok=tok, datei=datei)) == 200


def test_token_of_another_object_expired_or_forged_is_refused(env):
    c, ids, _ = env
    other = signing.sign_hls(ids["private_media"])
    assert _zugang(c, _uri("not_public", tok=other)) == 403
    old = signing.sign_hls(ids["not_public"], now=time.time() - signing.HLS_TTL_SECONDS - 120)
    assert _zugang(c, _uri("not_public", tok=old)) == 403
    good = signing.sign_hls(ids["not_public"])
    forged = good[:-1] + ("0" if good[-1] != "0" else "1")
    assert _zugang(c, _uri("not_public", tok=forged)) == 403
    # a read-link signature is not an HLS token
    r = signing.sign(ids["not_public"], 300)
    assert _zugang(c, _uri("not_public", tok=f"{ids['not_public']}.{r['exp']}.k1.{r['sig']}")) == 403


def test_token_of_an_ended_session_is_refused(env):
    c, ids, S = env
    tok = signing.sign_hls(ids["not_public"], sitzung=SESSION)
    assert _zugang(c, _uri("not_public", tok=tok)) == 200
    d = S()
    link_sitzung.beenden(d, SESSION, "test")
    d.commit()
    d.close()
    assert _zugang(c, _uri("not_public", tok=tok)) == 403


@pytest.mark.parametrize("uri", [
    _uri("tombstoned"),
    _uri("encrypted"),
    "/uploads/storage/media/arkturian/20261210_000000_nothing_00000000_transcoded/master.m3u8",
    "/uploads/storage/media/arkturian/" + _stem("public") + "_transcoded/../x/master.m3u8",
    "/uploads/storage/media/arkturian/" + _stem("public") + "_transcoded/master.mp4",
    "/uploads/storage/media/other-tenant/" + _stem("public") + "_transcoded/master.m3u8",
    "",
])
def test_unknown_gone_or_malformed_is_refused(env, uri):
    c, ids, _ = env
    assert _zugang(c, uri) == 403


def test_tombstoned_and_encrypted_refused_even_signed(env):
    c, ids, _ = env
    for name in ("tombstoned", "encrypted"):
        assert _zugang(c, _uri(name, tok=signing.sign_hls(ids[name]))) == 403


def test_making_a_video_private_closes_it_at_once(env):
    c, ids, S = env
    assert _zugang(c, _uri("public")) == 200
    d = S()
    d.query(StorageObject).filter(StorageObject.id == ids["public"]).update({"is_public": False})
    d.commit()
    d.close()
    assert _zugang(c, _uri("public")) == 403


def _signed_head(c, oid, sitzung=None):
    q = signing.link_query(signing.sign(oid, 300, sitzung=sitzung))
    return c.head(f"/storage/media/{oid}?{q}")


def test_signed_head_of_private_video_gives_signed_hls_url(env):
    c, ids, _ = env
    r = _signed_head(c, ids["not_public"], sitzung=SESSION)
    assert r.status_code == 200
    url = r.headers.get("x-hls-url")
    assert url and "/hs/" in url, url
    path = re.sub(r"^https://[^/]+", "", url)
    assert _zugang(c, path) == 200
    assert _zugang(c, path.replace("master.m3u8", "720p_000.ts")) == 200
    assert path.split("/hs/")[1].split("/")[0].endswith("." + SESSION)


def test_private_video_never_gets_the_unsigned_path_without_signing_keys(env, monkeypatch):
    c, ids, S = env
    from storage import hls_zugang
    monkeypatch.delenv("STORAGE_SIGN_ACTIVE_KID")
    d = S()
    obj = d.query(StorageObject).filter(StorageObject.id == ids["not_public"]).first()
    assert hls_zugang.url_fuer(obj, obj.hls_url) is None
    pub = d.query(StorageObject).filter(StorageObject.id == ids["public"]).first()
    assert hls_zugang.url_fuer(pub, pub.hls_url) == pub.hls_url
    d.close()


def test_public_video_keeps_its_plain_hls_url(env):
    c, ids, _ = env
    r = c.head(f"/storage/media/{ids['public']}")
    assert r.status_code == 200
    assert r.headers.get("x-hls-url") == f"https://h.example{_uri('public')}"


def _replaced(S, original_public=True, original_tombstoned=False):
    """A video replaced in place: the private replacement copy owns the HLS
    directory by its key, the original carries the same hls_url."""
    d = S()
    copy = StorageObject(object_key=f"{_stem('replacement')}.mp4", original_filename="r.mp4", file_url="/u/r.mp4",
                         mime_type="video/mp4", file_size_bytes=10, checksum="cr", owner_user_id=1,
                         tenant_id="arkturian", context="video-replace", is_public=False, metadata_json={},
                         transcoding_status="completed", hls_url=f"https://h.example{_uri('replacement')}")
    orig = StorageObject(object_key="20261210_110000_original_ffffffff.mov", original_filename="o.mov",
                         file_url="/u/o.mov", mime_type="video/quicktime", file_size_bytes=10, checksum="cr",
                         owner_user_id=1, tenant_id="arkturian", context="t", is_public=original_public,
                         metadata_json={}, transcoding_status="completed",
                         tombstoned_at=datetime(2026, 12, 1) if original_tombstoned else None,
                         hls_url=f"https://h.example{_uri('replacement')}")
    d.add_all([copy, orig])
    d.commit()
    ids = (copy.id, orig.id)
    d.close()
    return ids


def test_public_original_of_a_replaced_video_plays_the_copy_directory(env):
    c, ids, S = env
    copy_id, orig_id = _replaced(S)
    assert _zugang(c, _uri("replacement")) == 200
    assert _zugang(c, _uri("replacement", datei="720p_000.ts")) == 200


def test_replaced_video_stays_closed_when_no_user_is_public(env):
    c, ids, S = env
    copy_id, orig_id = _replaced(S, original_public=False)
    assert _zugang(c, _uri("replacement")) == 403
    assert _zugang(c, _uri("replacement", tok=signing.sign_hls(orig_id))) == 200
    assert _zugang(c, _uri("replacement", tok=signing.sign_hls(ids["not_public"]))) == 403


def test_tombstoned_public_original_does_not_open_the_copy_directory(env):
    c, ids, S = env
    _replaced(S, original_tombstoned=True)
    assert _zugang(c, _uri("replacement")) == 403
