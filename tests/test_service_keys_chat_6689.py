"""6689/I2: scripts/service_keys.py sets up the chat-signer key without hand edits.

The key gets exactly sign_scopes chat:* and publish_families chat. The
negative probes of #4359 hold for the new profile and for the wildcard
grammar. The created key then does its real work on the REST routes.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import Tenant, TenantAPIKey  # noqa: E402
from storage.env_file import EnvFile  # noqa: E402
from tests.test_route_profiles_3631 import AGENT, env  # noqa: E402,F401
from tests.test_service_keys_4359 import VAR, create, db, run  # noqa: E402,F401


def test_chat_signer_is_created_with_its_fixed_rights(db, tmp_path):  # noqa: F811
    envfile = tmp_path / "content.env"
    code, (res,), raw = create(db, envfile, profile="chat-signer", scope=None)
    assert code == 0 and res["action"] == "created", res
    assert res["key"]["scopes"] == ["chat:*"] and res["key"]["publish"] == ["chat"]
    value = EnvFile(envfile).get(VAR)
    assert value not in raw
    row = db().query(TenantAPIKey).filter_by(api_key=value).one()
    assert (row.route_profile, row.sign_tenants, row.sign_scopes, row.publish_families) == \
        ("chat-signer", "p3", "chat:*", "chat")
    code, (again,), _ = create(db, envfile, "--publish", "chat", profile="chat-signer", scope="chat:*")
    assert code == 0 and again["action"] == "unchanged"


@pytest.mark.parametrize("profile,scope,extra,code", [
    ("chat-signer", "chat:k-1", (), "scope_not_allowed"),               # chat-signer has exactly chat:*
    ("chat-signer", None, ("--publish", "content-post"), "publish_not_allowed"),
    ("project-uploader", "chat:*", (), "invalid_scope"),                # not a kind of this profile
    ("project-uploader", "chat:k-1", (), "scope_reserved"),             # chat: belongs to chat-signer
    ("project-uploader", "project-api:canvas", ("--publish", "chat"), "publish_not_allowed"),
    ("project-uploader", "chat:**", (), "invalid_scope"),
    ("project-uploader", "*", (), "invalid_scope"),
    ("youtube-uploader", None, ("--publish", "chat"), "publish_not_allowed"),
])
def test_refused_requests_store_nothing(db, tmp_path, profile, scope, extra, code):  # noqa: F811
    envfile = tmp_path / "dienst.env"
    rc, (res,), _ = create(db, envfile, *extra, profile=profile, scope=scope)
    assert rc == 2 and res["code"] == code, res
    assert not envfile.exists() and db().query(TenantAPIKey).count() == 0


def test_created_chat_signer_works_on_the_real_routes(env, tmp_path):  # noqa: F811
    import database
    c, oid, _ = env
    s = database.SessionLocal()
    s.add(Tenant(id="david", display_name="david"))
    s.commit()
    s.close()
    envfile = tmp_path / "content.env"
    code, (res,), _ = create(database.SessionLocal, envfile, tenant="david", profile="chat-signer", scope=None)
    assert code == 0, res
    h = {"X-API-KEY": EnvFile(envfile).get(VAR)}

    pub = c.post("/storage/grants/share", headers=h, json={"tenant": "david", "object_id": oid,
                                                            "from_scope": AGENT, "to_scopes": ["chat:k-7"]})
    assert pub.status_code == 200 and pub.json()["shared"] == ["chat:k-7"], pub.text
    sig = c.post("/storage/sign", headers=h, json={"tenant": "david", "scope": "chat:k-7", "ids": [oid], "ttl": 60})
    assert sig.status_code == 200 and sig.json()["items"][0]["signed"] is True
    assert c.post("/storage/sign", headers=h,
                  json={"tenant": "david", "scope": AGENT, "ids": [oid], "ttl": 60}).status_code == 403
    drop = c.post("/storage/grants/drop", headers=h, json={"tenant": "david", "scope": "chat:k-7"})
    assert drop.status_code == 200 and drop.json()["dropped"] == 1

    assert c.get("/storage/list", headers=h).status_code == 403          # outside the profile
    assert c.post("/storage/grants/move", headers=h,
                  json={"tenant": "david", "from_scope": AGENT, "to_scope": "cloud-session:X"}).status_code == 403
    assert c.delete(f"/storage/objects/{oid}", headers=h).status_code == 403
