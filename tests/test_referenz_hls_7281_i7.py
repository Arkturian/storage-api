"""Projekt 67 / I7 (#6294): Drive videos as references stream without a copy.

Real REST path through main.app (middleware, profile gate), no credentials of
a real instance. What the old code did wrong, and what is checked here:

- registering a reference video queued NO transcoding (the enqueue looked for
  a file under ref_<uuid>_.mp4 in the upload tree) → now queued with the
  checked file as source;
- the task read reference_path unchecked and wrote HLS next to the original →
  now only the handed-over checked path, output only in the upload tree;
- nginx kept serving the HLS of a deleted original → now 403;
- a changed original kept its old HLS → playing it re-checks and re-queues;
- new tenant roots needed a restart → runtime roots dir, read per call;
- no onboarding call → PUT/GET/DELETE /storage/referenz-wurzeln/{mandant}.
"""
import json
import os
import shutil
import subprocess
import sys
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
from models import StorageObject, TenantAPIKey, User  # noqa: E402

MASTER = "k-master-7281-i7-long-enough"
KUNDE = "k-kunde67-tenant-key"
ONBOARD = "k-referenz-wurzeln-profile"
INGEST = "k-ingest-profile-7281"
TENANT = "kunde67"
GATEWAY = "k-gateway-7281"


def _video(path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=duration=1:size=64x64:rate=5", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=60)


@pytest.fixture
def env(tmp_path, monkeypatch):
    from config import settings
    from storage import transcoding_helper
    from storage.service import generic_storage

    up = tmp_path / "up"
    monkeypatch.setattr(generic_storage, "upload_root", up)
    monkeypatch.setattr(generic_storage, "media_dir", up / "media")
    (up / "media").mkdir(parents=True)
    monkeypatch.setattr(settings, "STORAGE_UPLOAD_DIR", str(up))
    monkeypatch.setattr(settings, "API_KEY", MASTER)
    monkeypatch.setenv("AI_SCRATCH_DIR", str(tmp_path / "scratch"))
    views = tmp_path / "views"
    view = views / "kunde67-homepage"
    view.mkdir(parents=True)
    (view / "keep.txt").write_bytes(b"x")  # a root counts as present only when not empty
    monkeypatch.setenv("OPENCLOUD_VIEWS_ROOT", str(tmp_path / "ocviews-unused"))
    monkeypatch.setenv("OPENCLOUD_PROJECTS_ROOT", str(tmp_path / "oc" / "storage" / "users" / "projects"))
    monkeypatch.delenv("STORAGE_REFERENCE_ROOTS", raising=False)
    monkeypatch.setenv("STORAGE_REFERENCE_TENANT_ROOTS", f"{TENANT}={view}")
    monkeypatch.delenv("STORAGE_REFERENCE_ROOTS_DIR", raising=False)
    monkeypatch.delenv("STORAGE_REFERENCE_ROOT_PARENTS", raising=False)
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", json.dumps({"k1": "s" * 40}))
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")

    # Transcoding: on, but the queue is a list (no broker, no transcoding-api).
    queued = []
    monkeypatch.setattr(transcoding_helper.TranscodingHelper, "is_enabled", staticmethod(lambda: True))
    monkeypatch.setattr(transcoding_helper.TranscodingHelper, "should_transcode",
                        staticmethod(lambda mime: bool(mime) and mime.startswith("video/")))
    # tasks/__init__ pulls in the AI tasks (pysqlite3/chromadb, absent in the
    # test runner): load tasks.transcoding through a bare package instead.
    import importlib
    import types
    pkg = types.ModuleType("tasks")
    pkg.__path__ = [str(Path(__file__).resolve().parent.parent / "tasks")]
    monkeypatch.setitem(sys.modules, "tasks", pkg)
    if "celery" not in sys.modules:
        try:
            import celery  # noqa: F401
        except ImportError:  # the test runner has no celery: a stand-in with what the module uses
            fake_celery = types.ModuleType("celery")
            fake_celery.Task = type("Task", (), {})
            monkeypatch.setitem(sys.modules, "celery", fake_celery)
    fake_app = types.ModuleType("celery_app")

    class _App:
        @staticmethod
        def task(*a, **kw):
            return lambda fn: fn

        @staticmethod
        def send_task(name, args=(), kwargs=None):
            assert name == "tasks.transcoding.process_video_transcoding"
            queued.append((tuple(args), dict(kwargs or {})))

    fake_app.app = _App()
    monkeypatch.setitem(sys.modules, "celery_app", fake_app)
    monkeypatch.delitem(sys.modules, "tasks.base", raising=False)
    monkeypatch.delitem(sys.modules, "tasks.transcoding", raising=False)
    T = importlib.import_module("tasks.transcoding")

    class _Delay:
        @staticmethod
        def delay(*a, **kw):
            queued.append((a, kw))

    monkeypatch.setattr(T, "process_video_transcoding", _Delay)

    if "storage.hls_zugang" in sys.modules:
        sys.modules["storage.hls_zugang"]._cache.clear()
    from storage import references
    # absent on the commit before I7 (Gegenprobe): the cases must fail on behaviour, not here
    for cache in ("_refresh_done", "_refresh_running"):
        if hasattr(references, cache):
            getattr(references, cache).clear()
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    monkeypatch.setattr(main, "SessionLocal", S, raising=False)
    s = S()
    s.add(User(email="system@api", display_name="s", password_hash="", api_key="rnd-sys-7281",
               trust_level="admin", device_ids=[]))
    s.add_all([
        TenantAPIKey(api_key=KUNDE, tenant_id=TENANT, label="kunde67", is_active=True),
        TenantAPIKey(api_key=ONBOARD, tenant_id="arkturian", label="onboarding", is_active=True,
                     route_profile="referenz-wurzeln"),
        TenantAPIKey(api_key=INGEST, tenant_id="arkturian", label="ingest", is_active=True,
                     route_profile="ingest"),
        TenantAPIKey(api_key=GATEWAY, tenant_id="arkturian", label="mcp-gateway", is_active=True,
                     acts_as_email="system@api", may_assert_scope=True),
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
    from tenancy.config import get_tenant_id, get_tenant_id_optional
    main.app.dependency_overrides[get_tenant_id_optional] = lambda: TENANT
    main.app.dependency_overrides[get_tenant_id] = lambda: TENANT
    try:
        yield dict(c=TestClient(main.app, raise_server_exceptions=False), S=S, view=view, views=views,
                   up=up, queued=queued, tmp=tmp_path, mp=monkeypatch, T=T)
    finally:
        main.app.dependency_overrides.clear()


def _register(e, path, **extra):
    data = {"storage_mode": "reference", "reference_path": str(path), "original_filename": Path(path).name,
            "is_public": "true", "ai_mode": "none", "reuse_existing": "false"}
    data.update(extra)
    return e["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE}, data=data)


def _obj(e, oid):
    s = e["S"]()
    try:
        o = s.get(StorageObject, oid)
        s.expunge(o)
        return o
    finally:
        s.close()


def _set(e, oid, **kw):
    s = e["S"]()
    try:
        o = s.get(StorageObject, oid)
        for k, v in kw.items():
            setattr(o, k, v)
        s.commit()
    finally:
        s.close()


def _registered_video(e):
    vid = e["view"] / "film.mp4"
    _video(vid)
    r = _register(e, vid)
    assert r.status_code == 200, r.text
    return r.json()["id"], vid


# --- source and output ---------------------------------------------------------------

def test_reference_video_is_queued_with_checked_source(env):
    """Old: the enqueue stat'ed ref_<uuid>_.mp4 in the upload tree, failed, queued nothing."""
    oid, vid = _registered_video(env)
    assert env["queued"] == [((oid,), {"source_path": str(vid.resolve())})]
    assert _obj(env, oid).transcoding_status == "queued"
    assert not list(env["up"].rglob("film*")), "no copy of the original in storage"


def test_task_writes_hls_only_into_storage(env, monkeypatch):
    """Old: output_dir = <original's folder>/<stem>_transcoded (the Drive view)."""
    T = env["T"]
    from storage import transcoding_helper
    oid, vid = _registered_video(env)
    seen = {}

    def _fake(source_path, output_dir, storage_object_id):
        seen.update(source=source_path, out=output_dir)
        return True

    monkeypatch.setattr(transcoding_helper.TranscodingHelper, "transcode_video_sync", staticmethod(_fake))
    res = T._process_video_transcoding_impl(oid, source_path=str(vid.resolve()))
    assert res["success"], res
    o = _obj(env, oid)
    assert seen["source"] == vid.resolve()
    assert seen["out"] == env["up"] / "media" / o.tenant_id / f"{o.object_key.rsplit('.', 1)[0]}_transcoded"
    assert seen["out"].is_dir()
    assert env["view"] not in seen["out"].parents
    assert sorted(p.name for p in env["view"].iterdir()) == ["film.mp4", "keep.txt"]


def test_task_never_reads_unchecked_reference_path(env, monkeypatch):
    """Old: a reference without a checked path was transcoded from reference_path as stored."""
    T = env["T"]
    from storage import transcoding_helper
    oid, vid = _registered_video(env)
    called = []
    monkeypatch.setattr(transcoding_helper.TranscodingHelper, "transcode_video_sync",
                        staticmethod(lambda **kw: called.append(kw) or True))
    res = T._process_video_transcoding_impl(oid)
    assert not res["success"] and not called
    assert _obj(env, oid).transcoding_status == "failed"
    link = env["tmp"] / "link.mp4"
    link.symlink_to(vid)
    res = T._process_video_transcoding_impl(oid, source_path=str(link))
    assert not res["success"] and not called


def test_paid_analysis_of_a_reference_needs_the_right(env):
    """Negative probe (#4763 gate, unchanged): a gateway caller without
    storage:ki:analyse asking for vision on a reference gets 403, nothing stored or queued."""
    vid = env["view"] / "film.mp4"
    _video(vid)
    h = {"X-API-KEY": GATEWAY, "X-Grant-Scope-Restrict": "cloud-session:Gaia", "X-Caller-Tenant": TENANT}
    data = {"storage_mode": "reference", "reference_path": str(vid), "original_filename": "film.mp4",
            "ai_mode": "vision", "private": "true"}
    r = env["c"].post("/storage/upload", headers=h, data=data)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "ki_analyse_recht_fehlt", r.text
    assert env["queued"] == []
    s = env["S"]()
    try:
        assert s.query(StorageObject).count() == 0
    finally:
        s.close()


# --- the stream follows the original -------------------------------------------------

def _hls_uri(o):
    return f"/uploads/storage/media/{o.tenant_id}/{o.object_key.rsplit('.', 1)[0]}_transcoded/720p_000.ts"


def _zugang(e, o):
    return e["c"].get("/storage/hls-zugang", headers={"X-Original-URI": _hls_uri(o)})


def test_deleted_original_blocks_the_stream(env):
    """Old: nginx kept serving the HLS of a deleted original (200)."""
    oid, vid = _registered_video(env)
    o = _obj(env, oid)
    assert _zugang(env, o).status_code == 200
    vid.unlink()
    r = _zugang(env, o)
    assert r.status_code == 403 and r.headers["X-HLS-Zugang"] == "gesperrt"
    # the media endpoint answers 410 as before; the object stays
    m = env["c"].get(f"/storage/media/{oid}", headers={"X-API-KEY": KUNDE})
    assert m.status_code == 410 and m.json()["detail"]["code"] == "reference_missing"
    assert _obj(env, oid) is not None


def test_renamed_original_blocks_the_stream(env):
    oid, vid = _registered_video(env)
    vid.rename(vid.with_name("umbenannt.mp4"))
    assert _zugang(env, _obj(env, oid)).status_code == 403


def test_symlinked_original_blocks_the_stream(env):
    oid, vid = _registered_video(env)
    elsewhere = env["tmp"] / "fremd.mp4"
    shutil.copy(vid, elsewhere)
    vid.unlink()
    vid.symlink_to(elsewhere)
    assert _zugang(env, _obj(env, oid)).status_code == 403


def test_unmounted_root_does_not_block(env):
    """An empty mount point looks like a deleted folder: not a reason to block."""
    oid, vid = _registered_video(env)
    for p in env["view"].iterdir():
        p.unlink()
    assert _zugang(env, _obj(env, oid)).status_code == 200


def test_changed_original_renews_hls_after_streaming(env):
    """Old: a changed file kept its old HLS; nothing noticed it while streaming."""
    oid, vid = _registered_video(env)
    env["queued"].clear()
    before = _obj(env, oid).checksum
    vid.write_bytes(vid.read_bytes() + b"\0neu")
    os.utime(vid, ns=(1, 1))
    assert _zugang(env, _obj(env, oid)).status_code == 200   # background task runs in TestClient
    after = _obj(env, oid)
    assert after.checksum != before and after.reference_changed_at is not None
    assert env["queued"] == [((oid,), {"source_path": str(vid.resolve())})]
    assert _zugang(env, after).status_code == 200
    assert len(env["queued"]) == 1, "same state is not re-checked on every segment"


def test_media_read_of_changed_original_renews_hls(env):
    oid, vid = _registered_video(env)
    env["queued"].clear()
    vid.write_bytes(vid.read_bytes() + b"\0neu")
    os.utime(vid, ns=(2, 2))
    m = env["c"].get(f"/storage/media/{oid}", headers={"X-API-KEY": KUNDE})
    assert m.status_code == 200
    assert env["queued"] == [((oid,), {"source_path": str(vid.resolve())})]


# --- roots at runtime -------------------------------------------------------------------

def test_runtime_roots_file_without_restart(env):
    from storage import references
    d = env["tmp"] / "referenz-wurzeln.d"
    d.mkdir()
    env["mp"].setenv("STORAGE_REFERENCE_ROOTS_DIR", str(d))
    other = env["views"] / "neu-kunde"
    other.mkdir()
    assert other.resolve() not in references.reference_roots("neukunde")
    f = d / "neukunde"
    f.write_text(f"# test\n{other}\n")
    f.chmod(0o644)
    assert references.reference_roots("neukunde") == [other.resolve()]
    f.chmod(0o664)  # group-writable: refused
    assert references.reference_roots("neukunde") == []
    assert references.roots_file("../etc") is None


def test_personal_drive_is_never_a_root(env):
    from storage import references
    drive = env["tmp"] / "oc" / "storage" / "users" / "users" / "abc"
    drive.mkdir(parents=True)
    env["mp"].setenv("STORAGE_REFERENCE_TENANT_ROOTS", f"{TENANT}={drive}")
    assert references.reference_roots(TENANT) == []


# --- onboarding call -----------------------------------------------------------------------

@pytest.fixture
def onboarding(env):
    d = env["tmp"] / "referenz-wurzeln.d"
    d.mkdir()
    env["mp"].setenv("STORAGE_REFERENCE_ROOTS_DIR", str(d))
    env["mp"].setenv("STORAGE_REFERENCE_ROOT_PARENTS", str(env["views"]))
    neu = env["views"] / "neu-kunde"
    neu.mkdir()
    mounts = {neu.resolve(), env["view"].resolve()}
    import storage.referenz_wurzeln as RW
    env["mp"].setattr(RW.os.path, "ismount", lambda p: Path(p) in mounts)
    # root-owned assignments in production; the test runner is not root
    owners = env["tmp"] / "opencloud-views.d"
    owners.mkdir()
    env["mp"].setenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR", str(owners))
    env["mp"].setattr(RW, "_VERTRAUTE_UIDS", frozenset({os.getuid()}), raising=False)
    _assign(owners, neu, "neukunde")
    _assign(owners, env["view"], TENANT)
    env.update(dir=d, neu=neu, owners=owners)
    return env


def _assign(owners, view, mandant, mode=0o644, sicht=None):
    f = owners / f"{view.name}.json"
    f.write_text(json.dumps({"mandant": mandant, "space_id": "x", "sicht": sicht or str(view.resolve())}))
    f.chmod(mode)


def _put(e, key, mandant, pfad):
    return e["c"].put(f"/storage/referenz-wurzeln/{mandant}", headers={"X-API-KEY": key}, json={"pfad": str(pfad)})


def test_onboarding_put_is_idempotent_and_works_at_once(onboarding):
    e = onboarding
    r = _put(e, ONBOARD, "neukunde", e["neu"])
    assert r.status_code == 200, r.text
    assert r.json()["geaendert"] is True and r.json()["wurzeln"] == [str(e["neu"].resolve())]
    assert str(e["neu"].resolve()) in r.json()["wirksam"]
    r2 = _put(e, ONBOARD, "neukunde", e["neu"])
    assert r2.status_code == 200 and r2.json()["geaendert"] is False
    assert (e["dir"] / "neukunde").stat().st_mode & 0o777 == 0o644
    g = e["c"].get("/storage/referenz-wurzeln/neukunde", headers={"X-API-KEY": ONBOARD})
    assert g.status_code == 200 and g.json()["wurzeln"] == [str(e["neu"].resolve())]
    d1 = e["c"].delete("/storage/referenz-wurzeln/neukunde", headers={"X-API-KEY": ONBOARD},
                       params={"pfad": str(e["neu"].resolve())})
    assert d1.status_code == 200 and d1.json()["geaendert"] is True and d1.json()["wurzeln"] == []
    d2 = e["c"].delete("/storage/referenz-wurzeln/neukunde", headers={"X-API-KEY": ONBOARD},
                       params={"pfad": str(e["neu"].resolve())})
    assert d2.status_code == 200 and d2.json()["geaendert"] is False


def test_onboarded_root_lets_the_tenant_register(onboarding):
    """The tenant key registers under the new view without a restart."""
    e = onboarding
    s = e["S"]()
    s.add(TenantAPIKey(api_key="k-neukunde", tenant_id="neukunde", label="n", is_active=True))
    s.commit()
    s.close()
    (e["neu"] / "a.txt").write_bytes(b"hallo")
    e["mp"].setitem(main.app.dependency_overrides, __import__("tenancy.config", fromlist=["x"]).get_tenant_id_optional,
                    lambda: "neukunde")
    data = {"storage_mode": "reference", "reference_path": str(e["neu"] / "a.txt"), "original_filename": "a.txt",
            "is_public": "false", "private": "true", "ai_mode": "none"}
    before = e["c"].post("/storage/upload", headers={"X-API-KEY": "k-neukunde"}, data=data)
    assert before.status_code == 403
    assert _put(e, ONBOARD, "neukunde", e["neu"]).status_code == 200
    after = e["c"].post("/storage/upload", headers={"X-API-KEY": "k-neukunde"}, data=data)
    assert after.status_code == 200, after.text


@pytest.mark.parametrize("key,status,code", [
    (KUNDE, 403, "nicht_berechtigt"),
    (INGEST, 403, "route_profile_denied"),
])
def test_onboarding_needs_its_own_key(onboarding, key, status, code):
    r = _put(onboarding, key, "neukunde", onboarding["neu"])
    assert r.status_code == status and r.json()["detail"]["code"] == code
    assert not (onboarding["dir"] / "neukunde").exists()


def test_onboarding_without_key_is_401(onboarding):
    r = onboarding["c"].put("/storage/referenz-wurzeln/neukunde", json={"pfad": str(onboarding["neu"])})
    assert r.status_code == 401


def test_onboarding_admin_may(onboarding):
    r = _put(onboarding, MASTER, "neukunde", onboarding["neu"])
    assert r.status_code == 200, r.text


def test_onboarding_refuses_bad_paths(onboarding):
    e = onboarding
    outside = e["tmp"] / "anderswo"
    outside.mkdir()
    unmounted = e["views"] / "leer"
    unmounted.mkdir()
    link = e["views"] / "link"
    link.symlink_to(e["neu"])
    drive = e["tmp"] / "oc" / "storage" / "users" / "users" / "x"
    drive.mkdir(parents=True)
    cases = [
        (outside, 422, "pfad_ausserhalb"),
        (e["views"], 422, "pfad_ausserhalb"),
        (unmounted, 422, "keine_sicht"),
        (link, 422, "pfad_ungueltig"),
        (e["views"] / "fehlt", 404, "pfad_fehlt"),
        (f"{e['neu']}/../neu-kunde", 422, "pfad_ungueltig"),
        ("relativ/pfad", 422, "pfad_ungueltig"),
        (drive, 422, "persoenliches_laufwerk"),
    ]
    for pfad, status, code in cases:
        r = _put(e, ONBOARD, "neukunde", pfad)
        assert (r.status_code, r.json()["detail"]["code"]) == (status, code), (pfad, r.text)
    bad = _put(e, ONBOARD, "..", e["neu"])
    assert bad.status_code in (403, 404, 422)  # the client normalises ".." away; never written
    assert sorted(p.name for p in e["dir"].iterdir()) == []


def test_onboarding_off_without_dir(env):
    env["mp"].setenv("STORAGE_REFERENCE_ROOT_PARENTS", str(env["views"]))
    r = _put(env, ONBOARD, "neukunde", env["view"])
    assert r.status_code == 503 and r.json()["detail"]["code"] == "wurzel_verzeichnis_aus"


def test_onboarding_refuses_a_foreign_tenants_view(onboarding):
    """Cloud-worker 0412c801: the key must not put tenant B's view under tenant A."""
    e = onboarding
    r = _put(e, ONBOARD, "neukunde", e["view"])          # the view of kunde67
    assert r.status_code == 422 and r.json()["detail"]["code"] == "sicht_fremder_mandant"
    assert not (e["dir"] / "neukunde").exists()
    assert _put(e, ONBOARD, TENANT, e["view"]).status_code == 200   # its own tenant may


@pytest.mark.parametrize("schaden", ["fehlt", "gruppe_schreibt", "fremder_besitzer", "andere_sicht"])
def test_onboarding_needs_a_trustworthy_assignment(onboarding, schaden):
    e = onboarding
    f = e["owners"] / f"{e['neu'].name}.json"
    if schaden == "fehlt":
        f.unlink()
    elif schaden == "gruppe_schreibt":
        f.chmod(0o664)
    elif schaden == "fremder_besitzer":
        import storage.referenz_wurzeln as RW
        e["mp"].setattr(RW, "_VERTRAUTE_UIDS", frozenset({0}), raising=False)
    else:
        _assign(e["owners"], e["neu"], "neukunde", sicht="/srv/opencloud-views/anders")
    r = _put(e, ONBOARD, "neukunde", e["neu"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "sicht_ohne_zuordnung", r.text
    assert not (e["dir"] / "neukunde").exists()


def test_onboarding_off_without_owner_assignments(onboarding):
    onboarding["mp"].delenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR")
    r = _put(onboarding, ONBOARD, "neukunde", onboarding["neu"])
    assert r.status_code == 503 and r.json()["detail"]["code"] == "wurzel_verzeichnis_aus"
