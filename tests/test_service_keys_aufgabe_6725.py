"""6725/I2: scripts/service_keys.py sets up project-api's key for task attachments.

project-uploader takes aufgabe:* (the only wildcard of the profile) and
--publish aufgabe. The created key then works on the real routes: its own
upload bound to a task through the object grants route, a person's file
published to a task, both signed, the canvas still own-only.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from models import Tenant, TenantAPIKey  # noqa: E402
from storage.env_file import EnvFile  # noqa: E402
from tests.test_route_profiles_3631 import AGENT, OTHER, env  # noqa: E402,F401
from tests.test_service_keys_4359 import VAR, create, db, run  # noqa: E402,F401


def _create_project_key(S, envfile, *extra, tenant="p3"):
    args = ["create", "--profile", "project-uploader", "--tenant", tenant, "--label", "project-api",
            "--env-file", str(envfile), "--var", VAR, "--scope", "project-api:canvas", "--scope", "aufgabe:*",
            *extra]
    return run(S, *args)


def test_project_key_with_task_attachments(db, tmp_path):  # noqa: F811
    envfile = tmp_path / "dienst.env"
    code, (res,), _ = _create_project_key(db, envfile, "--publish", "aufgabe")
    assert code == 0 and res["action"] == "created", res
    assert sorted(res["key"]["scopes"]) == ["aufgabe:*", "project-api:canvas"]
    assert res["key"]["publish"] == ["aufgabe"]
    row = db().query(TenantAPIKey).filter_by(api_key=EnvFile(envfile).get(VAR)).one()
    assert (row.route_profile, row.sign_scopes, row.publish_families) == \
        ("project-uploader", "project-api:canvas,aufgabe:*", "aufgabe")
    code, (again,), _ = _create_project_key(db, envfile, "--publish", "aufgabe")
    assert code == 0 and again["action"] == "unchanged"


@pytest.mark.parametrize("scopes,extra,code", [
    (["project-api:canvas"], ("--publish", "aufgabe"), "publish_without_scope"),
    (["project-api:*"], (), "invalid_scope"),                         # wildcard only for aufgabe
    (["chat:*"], (), "invalid_scope"),
    (["aufgabe:*", "story:*"], (), "invalid_scope"),
])
def test_refused_requests_store_nothing(db, tmp_path, scopes, extra, code):  # noqa: F811
    envfile = tmp_path / "dienst.env"
    args = ["create", "--profile", "project-uploader", "--tenant", "p3", "--label", "x",
            "--env-file", str(envfile), "--var", VAR]
    for s in scopes:
        args += ["--scope", s]
    rc, (res,), _ = run(db, *args, *extra)
    assert rc == 2 and res["code"] == code, res
    assert not envfile.exists() and db().query(TenantAPIKey).count() == 0


def test_created_key_works_on_the_real_routes(env, tmp_path):  # noqa: F811
    import database
    c, oid, eng = env
    s = database.SessionLocal()
    s.add(Tenant(id="david", display_name="david"))
    s.commit()
    s.close()
    envfile = tmp_path / "dienst.env"
    code, (res,), _ = _create_project_key(database.SessionLocal, envfile, "--publish", "aufgabe", tenant="david")
    assert code == 0, res
    h = {"X-API-KEY": EnvFile(envfile).get(VAR)}

    # Its own upload: stored with the canvas scope, then bound to a task.
    up = c.post("/storage/upload", headers=h, data={"context": "t", "grant_scope": "project-api:canvas",
                                                    "private": "true", "is_public": "false", "reuse_existing": "false"},
                files={"file": ("a.bin", b"payload-6725", "application/octet-stream")})
    assert up.status_code == 200, up.text
    own = up.json()["id"]
    assert c.post(f"/storage/objects/{own}/grants", headers=h, json={"scope": "aufgabe:t-9"}).status_code == 200
    # An upload cannot bind a task directly.
    bad = c.post("/storage/upload", headers=h, data={"context": "t", "grant_scope": "aufgabe:t-9",
                                                     "private": "true", "is_public": "false", "reuse_existing": "false"},
                 files={"file": ("b.bin", b"payload-6725b", "application/octet-stream")})
    assert bad.status_code == 403 and bad.json()["detail"]["code"] == "scope_reserved"

    # An agent's file (the fixture object, owned by a person) published to the same task.
    pub = c.post("/storage/grants/share", headers=h, json={"tenant": "david", "object_id": oid,
                                                            "from_scope": AGENT, "to_scopes": ["aufgabe:t-9"]})
    assert pub.status_code == 200 and pub.json()["shared"] == ["aufgabe:t-9"], pub.text
    sig = c.post("/storage/sign", headers=h, json={"tenant": "david", "scope": "aufgabe:t-9", "ids": [own, oid], "ttl": 60})
    assert sig.status_code == 200
    assert [i.get("signed") for i in sig.json()["items"]] == [True, True], sig.json()

    # The same foreign object on the canvas scope stays own-only.
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO media_grants (object_id, scope, granted_by_user_id, granted_via) "
                          "VALUES (:o, 'project-api:canvas', 1, 'admin')"), {"o": oid})
    sig = c.post("/storage/sign", headers=h, json={"tenant": "david", "scope": "project-api:canvas", "ids": [oid], "ttl": 60})
    assert sig.json()["items"][0]["error"] == "not_granted"

    drop = c.post("/storage/grants/drop", headers=h, json={"tenant": "david", "scope": "aufgabe:t-9"})
    assert drop.status_code == 200 and drop.json()["dropped"] == 2
