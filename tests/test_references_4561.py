"""#4561: project files registered in place (no copy) on a customer instance.

Real REST path with a tenant key, no credentials of a real instance:
- roots come only from STORAGE_REFERENCE_*; no roots in the code (fail-closed)
- a reference under the tenant root registers and serves the file's bytes
- outside the root: 403
- a changed file serves the new bytes with a new checksum and reference_changed_at
- a vanished file answers 410 reference_missing; the object stays; only the
  check run writes reference_state=missing, and not for an empty/absent root
"""
import io
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from models import Base, StorageObject, TenantAPIKey, User  # noqa: E402
from public_default_fixture import PUBLIC_DEFAULT_TEST  # noqa: E402

KEY = "k-p3-4561-tenant-key"
FIXED = datetime(2026, 12, 1, 12, 0, 0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    import auth
    import config
    from storage import routes as R
    from storage.service import generic_storage

    monkeypatch.setattr(config.settings, "API_KEY", PUBLIC_DEFAULT_TEST)
    monkeypatch.setattr(auth.settings, "API_KEY", PUBLIC_DEFAULT_TEST)
    monkeypatch.setattr(generic_storage, "upload_root", tmp_path / "up")
    monkeypatch.setattr(generic_storage, "media_dir", tmp_path / "up" / "media")
    (tmp_path / "up" / "media" / "p3").mkdir(parents=True)
    monkeypatch.delenv("STORAGE_REFERENCE_ROOTS", raising=False)
    monkeypatch.delenv("STORAGE_REFERENCE_TENANT_ROOTS", raising=False)
    monkeypatch.setenv("OPENCLOUD_VIEWS_ROOT", str(tmp_path / "views"))
    monkeypatch.setenv("OPENCLOUD_PROJECTS_ROOT", str(tmp_path / "projects"))

    ablage = tmp_path / "Projekte" / "OPPN83" / "Ablage"
    ablage.mkdir(parents=True)
    firma = tmp_path / "Projekte" / "Firmenordner"
    firma.mkdir()
    (ablage / "01_Vertrag.txt").write_bytes(b"Fassung 1\n")
    (firma / "intern.txt").write_bytes(b"nicht freigegeben\n")

    eng = create_engine(f"sqlite:///{tmp_path / 't.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    import database
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add(User(email="system@api", display_name="s", password_hash="", api_key=PUBLIC_DEFAULT_TEST,
               trust_level="admin", device_ids=[]))
    s.add(TenantAPIKey(api_key=KEY, tenant_id="p3", label="p3 test", is_active=True))
    s.commit()
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    from database import get_db
    from tenancy.config import get_tenant_id, get_tenant_id_optional
    app = FastAPI()
    app.include_router(R.router, prefix="/storage")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_tenant_id_optional] = lambda: "p3"
    app.dependency_overrides[get_tenant_id] = lambda: "p3"
    return SimpleNamespace(c=TestClient(app), S=S, ablage=ablage, firma=firma, tmp=tmp_path,
                           mp=monkeypatch)


H = {"X-API-KEY": KEY}


def _roots(env):
    env.mp.setenv("STORAGE_REFERENCE_TENANT_ROOTS", f"p3={env.ablage}")


def _register(env, path):
    return env.c.post("/storage/upload", headers=H, data={
        "storage_mode": "reference", "reference_path": str(path), "original_filename": Path(path).name,
        "is_public": "false", "ai_mode": "none", "private": "true"})


def _obj(env, oid):
    s = env.S()
    try:
        o = s.get(StorageObject, oid)
        s.expunge(o)
        return o
    finally:
        s.close()


def test_no_roots_in_code_means_reference_off(env):
    """Without STORAGE_REFERENCE_* nobody may reference, not even the old annasacher default."""
    from storage import references
    assert references.reference_roots() == []
    assert references.reference_roots("annasacher") == []
    r = _register(env, env.ablage / "01_Vertrag.txt")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "reference_forbidden"


def test_register_and_serve_in_place(env):
    _roots(env)
    r = _register(env, env.ablage / "01_Vertrag.txt")
    assert r.status_code == 200, r.text
    oid = r.json()["id"]
    o = _obj(env, oid)
    assert o.storage_mode == "reference" and o.tenant_id == "p3"
    assert o.reference_state == "ok" and o.reference_mtime_ns and o.reference_size == 10
    assert not list((env.tmp / "up" / "media" / "p3").glob("*Vertrag*")), "no second copy"
    m = env.c.get(f"/storage/media/{oid}", headers=H)
    assert m.status_code == 200 and m.content == b"Fassung 1\n"
    assert r.json()["reference_state"] == "ok"


def test_outside_root_refused(env):
    _roots(env)
    r = _register(env, env.firma / "intern.txt")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "reference_path_forbidden"


def test_changed_file_new_checksum(env, monkeypatch):
    from storage import references
    monkeypatch.setattr(references, "_utcnow", lambda: FIXED)
    _roots(env)
    f = env.ablage / "01_Vertrag.txt"
    oid = _register(env, f).json()["id"]
    before = _obj(env, oid).checksum
    f.write_bytes(b"Fassung 2, laenger\n")
    os.utime(f, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
    m = env.c.get(f"/storage/media/{oid}", headers=H)
    assert m.status_code == 200 and m.content == b"Fassung 2, laenger\n"
    o = _obj(env, oid)
    assert o.checksum != before and o.file_size_bytes == 19
    assert o.reference_changed_at == FIXED
    assert o.reference_mtime_ns == 1_800_000_000_000_000_000


def test_missing_file_410_object_stays(env):
    _roots(env)
    f = env.ablage / "01_Vertrag.txt"
    (env.ablage / "02_Plan.txt").write_bytes(b"bleibt")  # the root stays mounted and non-empty
    oid = _register(env, f).json()["id"]
    f.unlink()
    m = env.c.get(f"/storage/media/{oid}", headers=H)
    assert m.status_code == 410, m.status_code
    assert m.json()["detail"]["code"] == "reference_missing"
    o = _obj(env, oid)
    assert o is not None and o.reference_state == "ok", "a read never writes missing"


def test_check_run_marks_and_restores(env):
    from scripts import reference_check
    _roots(env)
    f = env.ablage / "01_Vertrag.txt"
    keep = env.ablage / "02_Plan.txt"
    keep.write_bytes(b"bleibt")
    oid = _register(env, f).json()["id"]
    _register(env, keep)
    f.unlink()
    out = io.StringIO()
    s = env.S()
    summary = reference_check.run(s, out=out)
    s.close()
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert {"id": oid, "tenant": "p3", "status": "missing"} in lines
    assert summary["missing"] == 1 and summary["ok"] == 1
    assert _obj(env, oid).reference_state == "missing"
    f.write_bytes(b"Fassung 1\n")
    s = env.S()
    summary = reference_check.run(s, out=io.StringIO())
    s.close()
    assert summary["restored"] == 1 and _obj(env, oid).reference_state == "ok"


def test_check_run_skips_empty_root(env):
    """An unmounted share leaves an empty mount point: nothing is marked missing."""
    from scripts import reference_check
    _roots(env)
    f = env.ablage / "01_Vertrag.txt"
    oid = _register(env, f).json()["id"]
    f.unlink()  # the root is now empty, like an unmounted share
    s = env.S()
    summary = reference_check.run(s, out=io.StringIO())
    s.close()
    assert summary["skipped"] == 1 and summary["missing"] == 0
    assert _obj(env, oid).reference_state == "ok"


# --- behind the MCP gateway: the caller's verified home tenant decides ------------

def _guard(monkeypatch, *, admin, key_tenant):
    from storage import routes as R
    monkeypatch.setattr(R, "_is_privileged_admin", lambda u, db: admin)
    monkeypatch.setattr(R, "tenant_id_for_api_key", lambda key, db: key_tenant)
    return R


GW = SimpleNamespace(id=1, api_key="gateway", trust_level="admin")


def test_gateway_caller_tenant_gets_its_own_roots(env, monkeypatch):
    from fastapi import HTTPException
    from storage import origin_tenant
    _roots(env)
    R = _guard(monkeypatch, admin=False, key_tenant="arkturian")
    with origin_tenant.use("p3"):
        R._check_reference_upload("reference", str(env.ablage / "01_Vertrag.txt"), GW, object())
    with pytest.raises(HTTPException) as e:  # same call without the caller: the gateway's tenant has no root
        R._check_reference_upload("reference", str(env.ablage / "01_Vertrag.txt"), GW, object())
    assert e.value.detail["code"] == "reference_forbidden"


def test_gateway_admin_key_does_not_lend_admin_roots(env, monkeypatch):
    """An agent of another tenant behind an admin-keyed gateway never gets the operator roots."""
    from fastapi import HTTPException
    from storage import origin_tenant
    env.mp.setenv("STORAGE_REFERENCE_ROOTS", str(env.tmp / "Projekte"))
    R = _guard(monkeypatch, admin=True, key_tenant="arkturian")
    R._check_reference_upload("reference", str(env.firma / "intern.txt"), GW, object())  # admin itself: ok
    with origin_tenant.use("florian"), pytest.raises(HTTPException) as e:
        R._check_reference_upload("reference", str(env.firma / "intern.txt"), GW, object())
    assert e.value.detail["code"] == "reference_forbidden"


def test_read_uses_origin_tenant_roots(env):
    from storage import references
    _roots(env)
    f = env.ablage / "01_Vertrag.txt"
    obj = SimpleNamespace(id=9, tenant_id="arkturian", origin_tenant="p3", reference_path=str(f))
    assert references.path_at_read(obj) == f.resolve()
    obj.origin_tenant = None
    assert references.path_at_read(obj) is None


def test_unmounted_root_is_503_not_410(env):
    """Live finding 01.12.: a root that is not mounted made every file look deleted (410)."""
    _roots(env)
    f = env.ablage / "01_Vertrag.txt"
    oid = _register(env, f).json()["id"]
    f.unlink()  # the root is empty now, like an unmounted share
    m = env.c.get(f"/storage/media/{oid}", headers=H)
    assert m.status_code == 503, m.status_code
    assert m.json()["detail"]["code"] == "reference_root_unavailable"
    assert _obj(env, oid).reference_state == "ok"
