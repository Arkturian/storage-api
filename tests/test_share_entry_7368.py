"""#7368: on the share host a link only works with the name share_url names.

nginx sends files.<instance>/<id>[/<name>] to /storage/f/<id>[/<name>]. The
bare id, a wrong name, an unknown or deleted id are one and the same 404;
the right name (or an earlier one after a rename) continues as
/storage/media/<id> with all its rules. Tested on the real route, no key."""
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import StorageObject, User  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

DATA = b"%PDF-1.4 Bericht\n" * 50
CS = {k: f"{k:0<6}" + "a1b2c3d4e5f60718293a4b5c6d7e8f90" for k in ("pub", "jp", "priv", "gone")}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage.service import generic_storage
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", json.dumps({"k1": "x" * 40}))
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    monkeypatch.setenv("STORAGE_SHARE_BASE_URL", "https://files.example.test")
    up = tmp_path / "up"
    media = up / "media" / "arkturian"
    media.mkdir(parents=True)
    for attr, sub in (("upload_root", ""), ("media_dir", "media"), ("thumbnails_dir", "thumbnails"), ("webview_dir", "webview")):
        p = up / sub if sub else up
        p.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(generic_storage, attr, p)

    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    import database
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    monkeypatch.setattr(main, "SessionLocal", S)  # share entry and the HEAD branch in main.py
    s = S()
    owner = User(email="alex@x", display_name="a", password_hash="", api_key="ko", trust_level="user", device_ids=[])
    s.add(owner); s.commit()
    objs = {}
    for k, name, public in (("pub", "Bericht März 2026.pdf", True), ("jp", "報告.pdf", True),
                            ("priv", "Lohnzettel.pdf", False), ("gone", "Weg.pdf", True), ("nocs", "写真.pdf", True)):
        key = f"u{owner.id}_{k}.pdf"
        (media / key).write_bytes(DATA)
        o = StorageObject(object_key=key, tenant_id="arkturian", owner_user_id=owner.id, is_public=public,
                          original_filename=name, mime_type="application/pdf", file_size_bytes=len(DATA),
                          file_url=f"/uploads/storage/media/arkturian/{key}", ai_safety_status="completed",
                          checksum=None if k == "nocs" else CS[k],
                          metadata_json={} if public else {"private_media": True},
                          tombstoned_at=datetime.utcnow() if k == "gone" else None)
        s.add(o); s.commit()
        objs[k] = o.id
    owner_id = owner.id
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    def _cur():
        d = S()
        u = d.get(User, owner_id)
        d.expunge(u); d.close()
        return u

    main.app.dependency_overrides[get_db] = _db
    main.app.dependency_overrides[storage_routes.get_current_user] = _cur
    main.app.dependency_overrides[storage_routes.get_current_user_optional] = lambda: None
    try:
        yield SimpleNamespace(c=TestClient(main.app), S=S, objs=objs)
    finally:
        main.app.dependency_overrides.clear()


def _no_match(r):
    assert r.status_code == 404, (r.status_code, r.text[:200])
    return r.status_code, r.content, r.headers.get("cache-control"), r.headers.get("content-type")


def test_right_name_serves_the_file(env):
    r = env.c.get(f"/storage/f/{env.objs['pub']}/Bericht-Maerz-2026.pdf")
    assert r.status_code == 200, r.text[:300]
    assert r.content == DATA
    h = env.c.head(f"/storage/f/{env.objs['pub']}/Bericht-Maerz-2026.pdf")
    assert h.status_code == 200


def test_share_url_and_entry_agree(env):
    from storage.url_builder import build_share_url
    url = build_share_url(env.objs["pub"], "Bericht März 2026.pdf", True)
    path = url.replace("https://files.example.test", "/storage/f")
    assert env.c.get(path).status_code == 200


def test_bare_id_wrong_name_unknown_and_deleted_are_one_404(env):
    pub, gone = env.objs["pub"], env.objs["gone"]
    answers = {_no_match(env.c.get(p)) for p in (
        f"/storage/f/{pub}", f"/storage/f/{pub}/", f"/storage/f/{pub}/x.png", f"/storage/f/{pub}/bericht-maerz-2026.pdf",
        f"/storage/f/{pub}/falscher-name.pdf", "/storage/f/999999/Bericht-Maerz-2026.pdf", "/storage/f/999999",
        f"/storage/f/{gone}/Weg.pdf")}
    assert len(answers) == 1, answers
    assert next(iter(answers))[2] == "private, no-store"


def test_only_get_and_head(env):
    r = env.c.post(f"/storage/f/{env.objs['pub']}/Bericht-Maerz-2026.pdf")
    assert r.status_code == 404


def test_name_without_latin_letters_takes_the_checksum(env):
    from storage.url_builder import build_share_url
    jp = env.objs["jp"]
    url = build_share_url(jp, "報告.pdf", True, CS["jp"])
    assert url == f"https://files.example.test/{jp}/{CS['jp'][:12]}.pdf"
    assert env.c.get(url.replace("https://files.example.test", "/storage/f")).status_code == 200
    _no_match(env.c.get(f"/storage/f/{jp}"))
    _no_match(env.c.get(f"/storage/f/{jp}/pdf"))
    _no_match(env.c.get(f"/storage/f/{jp}/{CS['jp'][:11]}.pdf"))


def test_no_share_name_means_no_share_link(env):
    from storage.url_builder import build_share_url
    nocs = env.objs["nocs"]
    assert build_share_url(nocs, "写真.pdf", True, None) is None
    _no_match(env.c.get(f"/storage/f/{nocs}"))
    _no_match(env.c.get(f"/storage/f/{nocs}/pdf"))


def test_private_keeps_needing_the_signature(env):
    from storage import signing
    priv = env.objs["priv"]
    r = env.c.get(f"/storage/f/{priv}/Lohnzettel.pdf")
    assert r.status_code == 403, r.text[:200]
    qs = urlencode(signing.sign(priv, 60))
    r = env.c.get(f"/storage/f/{priv}/Lohnzettel.pdf?{qs}")
    assert r.status_code == 200 and r.content == DATA
    _no_match(env.c.get(f"/storage/f/{priv}?{qs}"))


def test_earlier_name_keeps_working_after_a_rename(env):
    pub = env.objs["pub"]
    r = env.c.patch(f"/storage/objects/{pub}", json={"original_filename": "Bericht April.pdf"})
    assert r.status_code == 200, r.text[:300]
    assert env.c.get(f"/storage/f/{pub}/Bericht-April.pdf").status_code == 200
    assert env.c.get(f"/storage/f/{pub}/Bericht-Maerz-2026.pdf").status_code == 200
    _no_match(env.c.get(f"/storage/f/{pub}"))
    s = env.S()
    assert s.get(StorageObject, pub).metadata_json["freigabe_namen"] == ["Bericht-Maerz-2026.pdf"]
    s.close()


def test_patch_of_metadata_neither_wipes_nor_forges_earlier_names(env):
    pub = env.objs["pub"]
    assert env.c.patch(f"/storage/objects/{pub}", json={"original_filename": "Neu.pdf"}).status_code == 200
    r = env.c.patch(f"/storage/objects/{pub}", json={"metadata_json": {"freigabe_namen": ["geraten.pdf"], "x": 1}})
    assert r.status_code == 200, r.text[:300]
    _no_match(env.c.get(f"/storage/f/{pub}/geraten.pdf"))
    assert env.c.get(f"/storage/f/{pub}/Bericht-Maerz-2026.pdf").status_code == 200
    r = env.c.patch(f"/storage/objects/{pub}", json={"metadata_json": {"x": 2}})
    assert r.status_code == 200
    assert env.c.get(f"/storage/f/{pub}/Bericht-Maerz-2026.pdf").status_code == 200


def test_rename_both_ways_in_one_patch(env):
    pub = env.objs["pub"]
    r = env.c.patch(f"/storage/objects/{pub}", json={"original_filename": "Zwei.pdf", "metadata_json": {"y": 1}})
    assert r.status_code == 200, r.text[:300]
    s = env.S()
    md = s.get(StorageObject, pub).metadata_json
    s.close()
    assert md["y"] == 1 and md["freigabe_namen"] == ["Bericht-Maerz-2026.pdf"]


def test_media_route_is_unchanged(env):
    assert env.c.get(f"/storage/media/{env.objs['pub']}").status_code == 200


def test_reset_of_metadata_keeps_earlier_names(env):
    pub = env.objs["pub"]
    assert env.c.patch(f"/storage/objects/{pub}", json={"original_filename": "Bericht April.pdf"}).status_code == 200
    assert env.c.patch(f"/storage/objects/{pub}", json={"metadata_json": None}).status_code == 200
    assert env.c.get(f"/storage/f/{pub}/Bericht-Maerz-2026.pdf").status_code == 200


def test_reset_of_metadata_with_a_rename_keeps_all_names(env):
    pub = env.objs["pub"]
    assert env.c.patch(f"/storage/objects/{pub}", json={"original_filename": "Bericht April.pdf"}).status_code == 200
    r = env.c.patch(f"/storage/objects/{pub}", json={"metadata_json": None, "original_filename": "Bericht Mai.pdf"})
    assert r.status_code == 200, r.text[:300]
    for n in ("Bericht-Maerz-2026.pdf", "Bericht-April.pdf", "Bericht-Mai.pdf"):
        assert env.c.get(f"/storage/f/{pub}/{n}").status_code == 200, n


def test_earlier_names_stay_in_the_row_and_out_of_every_answer(env):
    pub = env.objs["pub"]
    r = env.c.patch(f"/storage/objects/{pub}", json={"original_filename": "Bericht April.pdf"})
    assert r.status_code == 200 and "freigabe_namen" not in (r.json().get("metadata_json") or {})
    assert "Maerz" not in r.text
    r = env.c.get(f"/storage/objects/{pub}")
    assert r.status_code == 200, r.text[:300]
    assert "freigabe_namen" not in r.text and "Maerz" not in r.text
    r = env.c.get("/storage/list")
    assert r.status_code == 200 and "freigabe_namen" not in r.text and "Maerz" not in r.text
    s = env.S()
    assert s.get(StorageObject, pub).metadata_json["freigabe_namen"] == ["Bericht-Maerz-2026.pdf"]
    s.close()


def test_new_bytes_keep_the_checksum_name_of_the_old_link(env):
    jp = env.objs["jp"]
    s = env.S()
    o = s.get(StorageObject, jp)
    o.checksum = "ffffffffffff" + "0" * 20
    s.commit(); s.close()
    assert env.c.get(f"/storage/f/{jp}/ffffffffffff.pdf").status_code == 200
    assert env.c.get(f"/storage/f/{jp}/{CS['jp'][:12]}.pdf").status_code == 200


def test_a_new_object_has_no_history(env):
    s = env.S()
    o = StorageObject(object_key="k-neu", tenant_id="arkturian", owner_user_id=1, is_public=True,
                      original_filename="報告.pdf", mime_type="application/pdf", file_size_bytes=1,
                      checksum="c" * 32, metadata_json={})
    o.original_filename = "Neu.pdf"
    s.add(o); s.commit()
    assert "freigabe_namen" not in (o.metadata_json or {})
    s.close()


def test_health_says_the_share_entry_is_there(env):
    assert env.c.get("/health").json()["freigabe_eingang"] is True
