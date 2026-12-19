"""#6443 part 2/3: a Drive area marked "webseite" publishes itself.

Through the real sync and main.app. The views are plain folders with the
xattrs OpenCloud writes; the root-owned assignments are files of the test
runner (its uid stands in for root), ismount is answered by the test.
"""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_referenz_hls_7281_i7 import GATEWAY, _video, env  # noqa: E402,F401

from models import StorageObject  # noqa: E402

try:  # absent before: fail on behaviour, not on import
    from storage import webseiten as W
except ImportError:
    W = None

SPACE = "7ae527a2-d884-4722-83fb-ab21fef9817d$" + "11111111-2222-4333-8444-555555555555"


def _mit_id(p: Path) -> str:
    k = str(uuid.uuid4())
    os.setxattr(str(p), "user.oc.id", k.encode())
    return k


@pytest.fixture
def web(env, monkeypatch):  # noqa: F811
    from storage import referenz_wurzeln, drive_kennung
    from storage.service import generic_storage
    views = env["views"]
    if not hasattr(os, "setxattr"):
        pytest.skip("Python has no xattrs on this platform (#7418)")
    try:
        os.setxattr(str(env["view"] / "keep.txt"), "user.test", b"1")
    except OSError:
        pytest.skip("filesystem without user xattrs")
    monkeypatch.setattr(generic_storage, "thumbnails_dir", env["up"] / "thumbnails")
    monkeypatch.setattr(generic_storage, "webview_dir", env["up"] / "webview")
    monkeypatch.setenv("OPENCLOUD_VIEWS_ROOT", str(views))
    monkeypatch.setenv("OPENCLOUD_ALLOW_WRITABLE", "1")   # the test owns its folders
    monkeypatch.setenv("DEFAULT_TENANT_ID", "arkserver")
    monkeypatch.delenv("ABUSE_CHECK_ENABLED", raising=False)
    monkeypatch.setattr(drive_kennung, "suche", drive_kennung.KennungSuche())
    owners = env["tmp"] / "opencloud-views.d"
    owners.mkdir()
    monkeypatch.setenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR", str(owners))
    monkeypatch.setattr(referenz_wurzeln, "_VERTRAUTE_UIDS", frozenset({os.getuid()}), raising=False)
    gemountet = set()
    echt_statvfs = os.statvfs
    monkeypatch.setattr(os, "statvfs", lambda p: SimpleNamespace(f_flag=os.ST_RDONLY)
                        if isinstance(p, Path) and p in gemountet else echt_statvfs(p))
    monkeypatch.setattr(os.path, "ismount", lambda p: Path(p) in gemountet)
    env.update(owners=owners, gemountet=gemountet)
    return env


def _bereich(e, name, art="webseite", mandant="kunde67", mode=0o644, mounted=True):
    sicht = e["views"] / name
    (sicht / ".oc-nodes").mkdir(parents=True, exist_ok=True)   # as in every real view
    os.setxattr(str(sicht), "user.oc.space.id", SPACE.partition("$")[2].encode())   # read-only bindfs of its space
    daten = {"mandant": mandant, "space_id": SPACE, "sicht": str(sicht)}
    if art is not None:
        daten["art"] = art
    f = e["owners"] / f"{name}.json"
    f.write_text(json.dumps(daten))
    f.chmod(mode)
    if mounted:
        e["gemountet"].add(sicht)
    return sicht


def _datei(sicht, name, inhalt=b"PNGDATA-1"):
    p = sicht / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(inhalt)
    return p, _mit_id(p)


def _lauf(e):
    assert W is not None, "storage.webseiten does not exist"
    s = e["S"]()
    try:
        return asyncio.run(W.alle_abgleichen(s))
    finally:
        s.close()


def _alle(e):
    s = e["S"]()
    try:
        out = s.query(StorageObject).order_by(StorageObject.id).all()
        for o in out:
            s.expunge(o)
        return out
    finally:
        s.close()


def _anonym(e, oid):
    return e["c"].get(f"/storage/media/{oid}")


def test_file_in_web_area_is_public_without_an_agent(web):
    """Old: nothing registered it; a registered reference was private."""
    sicht = _bereich(web, "kunde-web")
    _datei(sicht, "bilder/logo.txt", b"hallo welt")
    out = _lauf(web)
    assert out["fehler"] == [] and len(out["bereiche"][0]["angelegt"]) == 1, out
    o = _alle(web)[0]
    assert o.is_public and o.origin_tenant == "kunde67" and o.collection_id == "webseite:kunde-web"
    r = _anonym(web, o.id)
    assert r.status_code == 200 and r.content == b"hallo welt"
    assert r.headers["cache-control"] == "public, max-age=300"


def test_ordinary_area_stays_private(web):
    sicht = _bereich(web, "kunde-intern", art=None)
    _datei(sicht, "a.txt")
    assert _lauf(web)["bereiche"] == [] and _alle(web) == []


def test_unknown_art_or_untrusted_assignment_publishes_nothing(web):
    _datei(_bereich(web, "kunde-x", art="oeffentlich"), "a.txt")
    _datei(_bereich(web, "kunde-y", mode=0o666), "b.txt")
    out = _lauf(web)
    assert out["bereiche"] == [] and len(out["fehler"]) == 2 and _alle(web) == []


def test_assignment_for_another_folder_is_refused(web):
    sicht = _bereich(web, "kunde-web")
    f = web["owners"] / "kunde-web.json"
    f.write_text(json.dumps({"mandant": "kunde67", "space_id": SPACE, "art": "webseite",
                             "sicht": str(web["tmp"] / "oc" / "storage" / "users" / "users" / "privat")}))
    f.chmod(0o644)
    _datei(sicht, "a.txt")
    out = _lauf(web)
    assert out["bereiche"] == [] and _alle(web) == []


def test_unmounted_view_changes_nothing(web):
    sicht = _bereich(web, "kunde-web")
    _datei(sicht, "a.txt")
    _lauf(web)
    o = _alle(web)[0]
    web["gemountet"].clear()
    out = _lauf(web)
    assert out["privat_gestellt"] == [] and _alle(web)[0].is_public
    assert o.id == _alle(web)[0].id


def test_renamed_file_keeps_its_public_link(web):
    sicht = _bereich(web, "kunde-web")
    p, _ = _datei(sicht, "a.txt", b"eins")
    _lauf(web)
    o = _alle(web)[0]
    (sicht / "neu").mkdir()
    p.rename(sicht / "neu" / "b.txt")
    assert _anonym(web, o.id).content == b"eins"
    _lauf(web)
    assert len(_alle(web)) == 1


def test_deleted_file_answers_410_for_everybody(web):
    sicht = _bereich(web, "kunde-web")
    p, _ = _datei(sicht, "a.txt")
    _lauf(web)
    o = _alle(web)[0]
    p.unlink()
    out = _lauf(web)
    assert out["bereiche"][0]["entzogen"] == [o.id]
    r = _anonym(web, o.id)
    assert r.status_code == 410 and r.json()["detail"]["code"] == "reference_missing"


def test_replaced_by_a_new_file_under_the_same_name_keeps_the_link(web):
    """Old: a new id means a new object; the page would point at the dead one."""
    sicht = _bereich(web, "kunde-web")
    p, alt = _datei(sicht, "logo.txt", b"alt")
    _lauf(web)
    o = _alle(web)[0]
    p.unlink()
    _datei(sicht, "logo.txt", b"neu!")
    out = _lauf(web)
    assert out["bereiche"][0]["uebernommen"] == [o.id] and out["bereiche"][0]["angelegt"] == []
    assert _anonym(web, o.id).content == b"neu!"
    assert len(_alle(web)) == 1


def test_area_losing_its_art_turns_private(web):
    sicht = _bereich(web, "kunde-web")
    _datei(sicht, "a.txt")
    _lauf(web)
    o = _alle(web)[0]
    _bereich(web, "kunde-web", art=None)
    out = _lauf(web)
    assert out["privat_gestellt"] == [o.id]
    assert _anonym(web, o.id).status_code == 403


def test_web_video_is_transcoded_and_streams_unsigned(web):
    sicht = _bereich(web, "kunde-web")
    vid = sicht / "film.mp4"
    _video(vid)
    _mit_id(vid)
    _lauf(web)
    o = _alle(web)[0]
    assert web["queued"] == [((o.id,), {"source_path": str(vid.resolve())})]
    uri = f"/uploads/storage/media/{o.tenant_id}/{o.object_key.rsplit('.', 1)[0]}_transcoded/720p_000.ts"
    r = web["c"].get("/storage/hls-zugang", headers={"X-Original-URI": uri})
    assert r.status_code == 200 and r.headers["X-HLS-Zugang"] == "oeffentlich"


def test_abuse_hit_keeps_it_off_the_net(web, monkeypatch):
    from storage import abuse_check

    async def pruefen(db, obj, anlass):
        obj.abuse_status, obj.is_public, obj.public_pending = "hit", False, False
        db.commit()
        return "hit"

    monkeypatch.setenv("ABUSE_CHECK_ENABLED", "1")
    monkeypatch.setenv("ABUSE_CHECK_MODE", "scharf")
    monkeypatch.setattr(abuse_check, "check", pruefen)
    sicht = _bereich(web, "kunde-web")
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, format="PNG")
    _datei(sicht, "bild.png", buf.getvalue())
    _lauf(web)
    o = _alle(web)[0]
    assert o.is_public is False and _anonym(web, o.id).status_code == 403


def test_queueing_a_video_never_loads_the_task_package(web, monkeypatch):
    """Live 13.12.: importing `tasks` opened the vector database, which the
    sync may not write. The run died and the video stayed "queued" for ever."""
    sicht = _bereich(web, "kunde-web")
    vid = sicht / "film.mp4"
    _video(vid)
    _mit_id(vid)
    monkeypatch.setitem(sys.modules, "tasks", None)            # any import of it fails
    monkeypatch.setitem(sys.modules, "tasks.transcoding", None)
    out = _lauf(web)
    assert out["bereiche"][0]["fehler"] == []
    assert len(web["queued"]) == 1 and _alle(web)[0].transcoding_status == "queued"


def test_queue_down_stops_no_other_file_and_is_made_up_for(web, monkeypatch):
    sicht = _bereich(web, "kunde-web")
    vid = sicht / "a-film.mp4"
    _video(vid)
    _mit_id(vid)
    _datei(sicht, "z-text.txt", b"hallo")
    app = sys.modules["celery_app"].app
    echt = app.send_task

    def kaputt(*a, **kw):
        raise ConnectionError("broker down")

    monkeypatch.setattr(type(app), "send_task", staticmethod(kaputt), raising=False)
    out = _lauf(web)
    film, text = _alle(web)
    assert any("broker down" in f for f in out["bereiche"][0]["fehler"])
    # queued only if it is in the queue; #7000: the object says why it is not
    assert film.transcoding_status == "nicht_eingerichtet" and "queue not reachable" in film.transcoding_error
    assert text.is_public and _anonym(web, text.id).status_code == 200
    monkeypatch.setattr(type(app), "send_task", staticmethod(echt), raising=False)
    out = _lauf(web)
    assert out["bereiche"][0]["fehler"] == [] and len(web["queued"]) == 1
    _lauf(web)
    assert len(web["queued"]) == 1, "queued once, not on every run"


def test_changed_video_with_a_stream_and_queue_down_is_made_up_for_once(web, monkeypatch):
    """#7000 M1: new bytes in a video that already has a stream, queue down. The
    attempt says so (not "queued" for nobody) and the next run queues it once."""
    sicht = _bereich(web, "kunde-web")
    vid = sicht / "a-film.mp4"
    _video(vid)
    _mit_id(vid)
    _lauf(web)
    (film,) = _alle(web)
    s = web["S"]()
    o = s.get(StorageObject, film.id)
    o.transcoding_status, o.hls_url = "completed", "https://x/media/arkserver/a_transcoded/master.m3u8"
    s.commit()
    s.close()
    queued_vorher = len(web["queued"])
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=5",
                    "-pix_fmt", "yuv420p", str(vid)], check=True, timeout=60)  # other bytes, same file and Drive id
    app = sys.modules["celery_app"].app
    echt = app.send_task

    def kaputt(*a, **kw):
        raise ConnectionError("broker down")

    monkeypatch.setattr(type(app), "send_task", staticmethod(kaputt), raising=False)
    _lauf(web)
    (film,) = _alle(web)
    assert film.transcoding_status == "nicht_eingerichtet" and "queue not reachable" in film.transcoding_error
    monkeypatch.setattr(type(app), "send_task", staticmethod(echt), raising=False)
    _lauf(web)
    assert len(web["queued"]) == queued_vorher + 1 and _alle(web)[0].transcoding_status == "queued"
    _lauf(web)
    assert len(web["queued"]) == queued_vorher + 1, "made up for once, not on every run"


def _gateway(e, kunde, **params):
    """What assets_list of a customer's agent becomes at the gateway."""
    r = e["c"].get("/storage/list", params=params, headers={
        "X-API-KEY": GATEWAY, "X-Grant-Scope-Restrict": f"cloud-session:agent-{kunde}", "X-Caller-Tenant": kunde})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_customers_agent_finds_the_address_of_its_file(web, monkeypatch):
    """Old: the objects lay in the default tenant, the gateway lists its own."""
    import main
    from tenancy.config import get_tenant_id, get_tenant_id_optional
    for dep in (get_tenant_id, get_tenant_id_optional):
        # the gateway key's tenant. Not through monkeypatch: it would undo this
        # after `env` has cleared the overrides and leave one behind.
        main.app.dependency_overrides[dep] = lambda: "arkturian"
    monkeypatch.setenv("STORAGE_WEBSEITEN_TENANT", "arkturian")
    monkeypatch.setenv("STORAGE_SHARE_BASE_URL", "https://files.test")
    sicht = _bereich(web, "kunde-web")
    _datei(sicht, "Bilder/logo.txt", b"hallo")
    _lauf(web)
    o = _alle(web)[0]
    for mine in ("true", "false"):
        treffer = _gateway(web, "kunde67", collection_id="webseite:kunde-web", name="logo", mine=mine)
        assert [i["id"] for i in treffer] == [o.id], mine
    assert treffer[0]["share_url"] == f"https://files.test/{o.id}/logo.txt"
    assert treffer[0]["reference_path"] == str(sicht / "Bilder" / "logo.txt"), "its own file"
    assert [i["id"] for i in _gateway(web, "kunde67", collection_like="webseite:")] == [o.id]
    # another customer's agent: public like for anyone, but no folder, and not "mine"
    assert _gateway(web, "anderer", mine="true") == []
    for i in _gateway(web, "anderer", collection_id="webseite:kunde-web", mine="false"):
        assert i["reference_path"] is None and "binding" not in (i["ai_context_metadata"] or {})
    d = web["c"].get(f"/storage/objects/{o.id}", headers={
        "X-API-KEY": GATEWAY, "X-Grant-Scope-Restrict": "cloud-session:x", "X-Caller-Tenant": "anderer"}).json()
    assert d.get("reference_path") is None and "Bilder" not in str(d)


@pytest.mark.parametrize("wie", ["anderer_space", "schreibbar"])
def test_web_area_with_a_wrong_mount_publishes_nothing(web, monkeypatch, wie):
    """#6799 M2: whatever is mounted there instead must not go online."""
    sicht = _bereich(web, "kunde-web")
    _datei(sicht, "alt.png")
    _lauf(web)
    alt = _alle(web)[0]
    assert alt.is_public
    if wie == "anderer_space":
        os.setxattr(str(sicht), "user.oc.space.id", b"fremd")
    else:
        monkeypatch.setattr(os, "statvfs", lambda p: SimpleNamespace(f_flag=0))
    _datei(sicht, "fremd.png", b"PNGDATA-fremd")
    out = _lauf(web)
    assert out["bereiche"] == [] and any("nothing changes" in f for f in out["fehler"])
    assert [o.id for o in _alle(web)] == [alt.id] and _alle(web)[0].is_public
    assert _anonym(web, alt.id).status_code == 503
