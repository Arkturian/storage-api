"""#4359: route-profile keys created by a command, not by hand.

The customer run sets up project-api on a fresh instance. It needs a key of
that instance's storage-api limited to project-uploader. These tests drive
scripts/service_keys.py end to end and then use the key it wrote on the real
REST routes.
"""
import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import models  # noqa: E402
from models import Tenant, TenantAPIKey  # noqa: E402
from scripts import service_keys as cli  # noqa: E402
from storage.env_file import EnvFile  # noqa: E402
from storage.service_keys import fingerprint  # noqa: E402
from tests.test_route_profiles_3631 import env  # noqa: E402,F401

SCOPE = "project-api:canvas"
VAR = "PROJECT_API_STORAGE_SCHLUESSEL"


@pytest.fixture
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path/'k.db'}")
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    s.add(Tenant(id="p3", display_name="P3"))
    s.commit()
    s.close()
    return S


def run(S, *argv):
    buf = io.StringIO()
    code = cli.main(list(argv), session_factory=S, out=buf)
    lines = [json.loads(x) for x in buf.getvalue().splitlines()]
    return code, lines, buf.getvalue()


def create(S, envfile, *extra, scope=SCOPE, tenant="p3", profile="project-uploader"):
    args = ["create", "--profile", profile, "--tenant", tenant, "--label", "project-api canvas",
            "--env-file", str(envfile), "--var", VAR]
    if scope:
        args += ["--scope", scope]
    return run(S, *args, *extra)


def test_create_writes_only_the_file_and_stores_a_profile_key(db, tmp_path):
    envfile = tmp_path / "etc" / "dienst.env"
    code, (res,), raw = create(db, envfile)
    assert code == 0 and res["action"] == "created"
    value = EnvFile(envfile).get(VAR)
    assert value and len(value) >= 40
    assert value not in raw                                  # never printed
    assert res["key"]["fingerprint"] == fingerprint(value) and res["key"]["length"] == len(value)
    assert stat.S_IMODE(os.stat(envfile).st_mode) == 0o600
    s = db()
    row = s.query(TenantAPIKey).filter_by(api_key=value).one()
    assert (row.route_profile, row.tenant_id, row.sign_tenants, row.sign_scopes, row.is_active) == \
        ("project-uploader", "p3", "p3", SCOPE, True)
    assert s.get(Tenant, "p3").default_api_key is None       # never the tenant's general key


def test_second_run_changes_nothing(db, tmp_path):
    envfile = tmp_path / "dienst.env"
    create(db, envfile)
    first = envfile.read_bytes()
    code, (res,), _ = create(db, envfile)
    assert code == 0 and res["action"] == "unchanged"
    assert envfile.read_bytes() == first
    assert db().query(TenantAPIKey).count() == 1
    assert list(tmp_path.glob("dienst.env.bak-*")) == []


def test_other_lines_stay_and_a_backup_is_kept(db, tmp_path):
    envfile = tmp_path / "dienst.env"
    envfile.write_text("# project-api\nPORT=8123\nexport OTHER_SECRET='x y'\n")
    os.chmod(envfile, 0o644)
    code, (res,), _ = create(db, envfile)
    assert code == 0
    text = envfile.read_text()
    assert text.startswith("# project-api\nPORT=8123\nexport OTHER_SECRET='x y'\n")
    assert text.count(f"{VAR}=") == 1
    assert stat.S_IMODE(os.stat(envfile).st_mode) == 0o640  # no bits for others
    backup = Path(res["backup"])
    assert backup.read_text() == "# project-api\nPORT=8123\nexport OTHER_SECRET='x y'\n"
    assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600


def test_foreign_value_in_the_variable_is_refused(db, tmp_path):
    envfile = tmp_path / "dienst.env"
    envfile.write_text(f"{VAR}=some-old-core-key\n")
    code, (res,), _ = create(db, envfile)
    assert code == 2 and res["code"] == "var_in_use"
    assert envfile.read_text() == f"{VAR}=some-old-core-key\n"
    assert db().query(TenantAPIKey).count() == 0


def test_rotate_replaces_and_deactivates_the_old_key(db, tmp_path):
    envfile = tmp_path / "dienst.env"
    create(db, envfile)
    old = EnvFile(envfile).get(VAR)
    code, (res,), _ = create(db, envfile, "--rotate")
    new = EnvFile(envfile).get(VAR)
    assert code == 0 and res["action"] == "rotated" and new != old
    assert res["deactivated"]["fingerprint"] == fingerprint(old)
    s = db()
    assert s.query(TenantAPIKey).filter_by(api_key=old).one().is_active is False
    assert s.query(TenantAPIKey).filter_by(api_key=new).one().is_active is True


def test_rotate_never_replaces_a_key_without_profile(db, tmp_path):
    s = db()
    s.add(TenantAPIKey(api_key="general-tenant-key-4359", tenant_id="p3", is_active=True))
    s.commit()
    envfile = tmp_path / "dienst.env"
    envfile.write_text(f"{VAR}=general-tenant-key-4359\n")
    code, (res,), _ = create(db, envfile, "--rotate")
    assert code == 2 and res["code"] == "not_a_profile_key"
    assert db().query(TenantAPIKey).filter_by(api_key="general-tenant-key-4359").one().is_active is True


@pytest.mark.parametrize("profile,scope,code", [
    ("project-uploader", None, "scope_required"),
    ("youtube-uploader", SCOPE, "scope_not_allowed"),
    ("cloud-node", None, "profile_not_supported"),
    ("portal-signer", None, "profile_not_supported"),
    ("project-uploader", "project-api:*", "invalid_scope"),
])
def test_refused_requests_store_nothing(db, tmp_path, profile, scope, code):
    envfile = tmp_path / "dienst.env"
    rc, (res,), _ = create(db, envfile, profile=profile, scope=scope)
    assert rc == 2 and res["code"] == code
    assert not envfile.exists() and db().query(TenantAPIKey).count() == 0


def test_unknown_tenant_is_refused(db, tmp_path):
    rc, (res,), _ = create(db, tmp_path / "dienst.env", tenant="nobody")
    assert rc == 2 and res["code"] == "tenant_unknown"


def test_list_and_revoke_by_fingerprint(db, tmp_path):
    envfile = tmp_path / "dienst.env"
    create(db, envfile)
    value = EnvFile(envfile).get(VAR)
    code, rows, raw = run(db, "list")
    assert code == 0 and [r["fingerprint"] for r in rows] == [fingerprint(value)] and value not in raw
    code, (res,), _ = run(db, "revoke", "--fp", fingerprint(value))
    assert code == 0 and res["key"]["active"] is False
    assert db().query(TenantAPIKey).filter_by(api_key=value).one().is_active is False
    code, (res,), _ = run(db, "revoke", "--fp", fingerprint(value))
    assert code == 2 and res["code"] == "not_found"


def test_revoke_refuses_keys_without_profile(db):
    s = db()
    s.add(TenantAPIKey(api_key="general-tenant-key-4359", tenant_id="p3", is_active=True))
    s.commit()
    code, (res,), _ = run(db, "revoke", "--fp", fingerprint("general-tenant-key-4359"))
    assert code == 2 and res["code"] == "not_a_profile_key"


def test_failed_commit_restores_the_file(db, tmp_path, monkeypatch):
    envfile = tmp_path / "dienst.env"
    envfile.write_text("PORT=1\n")
    from sqlalchemy.orm import Session

    def boom(self):
        raise RuntimeError("db down")
    monkeypatch.setattr(Session, "commit", boom)
    with pytest.raises(RuntimeError):
        create(db, envfile)
    assert envfile.read_text() == "PORT=1\n"


def test_created_key_works_on_the_real_routes(env, tmp_path):
    """The key from the command uploads privately and is refused outside its profile."""
    import database
    c, _, eng = env
    s = database.SessionLocal()
    s.add(Tenant(id="david", display_name="david"))
    s.commit()
    s.close()
    envfile = tmp_path / "dienst.env"
    code, (res,), _ = create(database.SessionLocal, envfile, tenant="david")
    assert code == 0, res
    key = EnvFile(envfile).get(VAR)
    h = {"X-API-KEY": key}

    up = c.post("/storage/upload", headers=h, data={"context": "t", "grant_scope": SCOPE, "private": "true", "is_public": "false", "reuse_existing": "false"},
                files={"file": ("a.bin", b"payload-4359", "application/octet-stream")})
    assert up.status_code == 200, up.text
    assert up.json()["is_public"] is False
    oid = up.json()["id"]
    sig = c.post("/storage/sign", headers=h, json={"tenant": "david", "scope": SCOPE, "ids": [oid], "ttl": 60})
    assert sig.status_code == 200 and sig.json()["items"][0]["signed"] is True

    assert c.get("/storage/list", headers=h).status_code == 403          # outside the profile
    assert c.delete(f"/storage/objects/{oid}", headers=h).status_code == 403

    run(database.SessionLocal, "revoke", "--fp", fingerprint(key))
    assert c.post("/storage/upload", headers=h, data={"grant_scope": SCOPE, "private": "true", "is_public": "false", "reuse_existing": "false"},
                  files={"file": ("b.bin", b"x", "application/octet-stream")}).status_code == 401


def test_command_line_prints_only_json(tmp_path):
    """The real entry point, as the customer run calls it: stdout is JSON only."""
    import subprocess
    dbfile = tmp_path / "cli.db"
    eng = create_engine(f"sqlite:///{dbfile}")
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    s.add(Tenant(id="p3", display_name="P3"))
    s.commit()
    s.close()
    root = Path(__file__).resolve().parent.parent
    envfile = tmp_path / "dienst.env"
    environ = {**os.environ, "DATABASE_URL": f"sqlite:///{dbfile}",
               "TENANT_CONFIG_PATH": str(tmp_path / "tenants.json"),
               "STORAGE_UPLOAD_DIR": str(tmp_path / "uploads")}
    p = subprocess.run([sys.executable, str(root / "scripts" / "service_keys.py"), "create",
                        "--profile", "project-uploader", "--tenant", "p3", "--scope", SCOPE,
                        "--label", "project-api", "--env-file", str(envfile), "--var", VAR],
                       capture_output=True, text=True, env=environ, cwd=tmp_path, timeout=120)
    assert p.returncode == 0, p.stderr[-2000:]
    lines = p.stdout.splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["action"] == "created"
    value = EnvFile(envfile).get(VAR)
    assert value not in p.stdout and value not in p.stderr
