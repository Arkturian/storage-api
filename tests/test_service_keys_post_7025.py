"""#7025: scripts/service_keys.py sets up the content-api signing key
(post-signer) of an instance without hand edits.

The key gets exactly sign_scopes content-post:* in its own tenant, publish
kind content-post and is_service (binding for a person). On the real routes
it signs, binds, unbinds and publishes post media, and nothing else.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import MediaGrant, Tenant, TenantAPIKey  # noqa: E402
from storage.env_file import EnvFile  # noqa: E402
from tests.test_route_profiles_3631 import AGENT, OWNER, env  # noqa: E402,F401
from tests.test_service_keys_4359 import VAR, create, db, run  # noqa: E402,F401


def test_post_signer_is_created_with_its_fixed_rights(db, tmp_path):  # noqa: F811
    envfile = tmp_path / "content.env"
    code, (res,), raw = create(db, envfile, profile="post-signer", scope=None)
    assert code == 0 and res["action"] == "created", res
    assert res["key"]["scopes"] == ["content-post:*"] and res["key"]["publish"] == ["content-post"]
    value = EnvFile(envfile).get(VAR)
    assert value not in raw
    row = db().query(TenantAPIKey).filter_by(api_key=value).one()
    assert (row.route_profile, row.sign_tenants, row.sign_scopes, row.publish_families, row.is_service) == \
        ("post-signer", "p3", "content-post:*", "content-post", True)
    assert not (row.may_assert_origin or row.may_assert_scope or row.may_set_owner or row.may_attach_hls
                or row.may_sign_encrypted or row.may_create_share_links or row.may_sign_intern)
    code, (again,), _ = create(db, envfile, "--publish", "content-post", profile="post-signer",
                               scope="content-post:*")
    assert code == 0 and again["action"] == "unchanged"


@pytest.mark.parametrize("scope,extra,code", [
    ("content-post:12", (), "scope_not_allowed"),         # exactly content-post:*
    ("chat:*", (), "scope_not_allowed"),
    (None, ("--publish", "chat"), "publish_not_allowed"),
    (None, ("--publish", "aufgabe"), "publish_not_allowed"),
])
def test_refused_post_signer_requests_store_nothing(db, tmp_path, scope, extra, code):  # noqa: F811
    envfile = tmp_path / "content.env"
    rc, (res,), _ = create(db, envfile, *extra, profile="post-signer", scope=scope)
    assert rc == 2 and res["code"] == code, res
    assert not envfile.exists() and db().query(TenantAPIKey).count() == 0


def test_created_post_signer_works_on_the_real_routes(env, tmp_path):  # noqa: F811
    import database
    c, oid, _ = env
    s = database.SessionLocal()
    s.add(Tenant(id="david", display_name="david"))
    s.commit()
    s.close()
    envfile = tmp_path / "content.env"
    code, (res,), _ = create(database.SessionLocal, envfile, tenant="david", profile="post-signer", scope=None)
    assert code == 0, res
    h = {"X-API-KEY": EnvFile(envfile).get(VAR)}

    # bind for the person (media_bind), sign in the post, unbind
    b = c.post(f"/storage/objects/{oid}/grants", headers={**h, "X-On-Behalf-Of": OWNER},
               json={"scope": "content-post:7"})
    assert b.status_code in (200, 201), b.text
    sig = c.post("/storage/sign", headers=h, json={"tenant": "david", "scope": "content-post:7", "ids": [oid],
                                                    "ttl": 60})
    assert sig.status_code == 200 and sig.json()["items"][0]["signed"] is True, sig.text
    u = c.delete(f"/storage/objects/{oid}/grants", headers={**h, "X-On-Behalf-Of": OWNER},
                 params={"scope": "content-post:7"})
    assert u.status_code in (200, 204), u.text

    # publish an agent's own file to a post (#6956 step), and unshare it again
    pub = c.post("/storage/grants/share", headers=h, json={"tenant": "david", "object_id": oid,
                                                            "from_scope": AGENT, "to_scopes": ["content-post:8"]})
    assert pub.status_code == 200 and pub.json()["shared"] == ["content-post:8"], pub.text
    assert c.post("/storage/grants/share", headers=h,
                  json={"tenant": "david", "object_id": oid, "from_scope": AGENT,
                        "to_scopes": ["chat:k-1"]}).status_code == 403

    # nothing outside content-post, nothing outside its own tenant, nothing outside the profile
    assert c.post("/storage/sign", headers=h,
                  json={"tenant": "david", "scope": AGENT, "ids": [oid], "ttl": 60}).status_code == 403
    assert c.post("/storage/sign", headers=h,
                  json={"tenant": "arkturian", "scope": "content-post:7", "ids": [oid], "ttl": 60}).status_code == 403
    assert c.get("/storage/list", headers=h).status_code == 403
    assert c.get(f"/storage/media/{oid}", headers=h).status_code == 403
    assert c.post("/storage/grants/move", headers=h,
                  json={"tenant": "david", "from_scope": AGENT, "to_scope": "content-post:9"}).status_code == 403
    assert c.post("/storage/grants/drop", headers=h, json={"tenant": "david", "scope": "content-post:8"}).status_code == 403
    assert c.delete(f"/storage/objects/{oid}", headers=h).status_code == 403
    assert c.post(f"/storage/objects/{oid}/share-link", headers=h, json={}).status_code == 403


def _grants(oid):
    import database
    s = database.SessionLocal()
    try:
        return {g.scope for g in s.query(MediaGrant).filter(MediaGrant.object_id == oid)}
    finally:
        s.close()


def _post_signer(env, tmp_path):  # noqa: F811
    import database
    s = database.SessionLocal()
    s.add(Tenant(id="david", display_name="david"))
    s.commit()
    s.close()
    envfile = tmp_path / "content.env"
    code, (res,), _ = create(database.SessionLocal, envfile, tenant="david", profile="post-signer", scope=None)
    assert code == 0, res
    return {"X-API-KEY": EnvFile(envfile).get(VAR)}


@pytest.mark.parametrize("scope", ["chat:k-1", "cloud-session:Fremd", "cloud-user:99", "aufgabe:5", "project-api:canvas"])
def test_post_signer_binds_and_unbinds_nothing_outside_content_post(env, tmp_path, scope):  # noqa: F811
    c, oid, _ = env
    h = _post_signer(env, tmp_path)
    before = _grants(oid)
    r = c.post(f"/storage/objects/{oid}/grants", headers={**h, "X-On-Behalf-Of": OWNER}, json={"scope": scope})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "scope_not_allowed", r.text
    assert _grants(oid) == before
    # an existing binding outside content-post stays: AGENT was bound at upload
    r = c.delete(f"/storage/objects/{oid}/grants", headers={**h, "X-On-Behalf-Of": OWNER}, params={"scope": AGENT})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "scope_not_allowed", r.text
    assert AGENT in _grants(oid) and _grants(oid) == before


def test_post_signer_binds_and_unbinds_nothing_of_another_tenant(env, tmp_path):  # noqa: F811
    import database
    from models import StorageObject, User
    c, _, _ = env
    h = _post_signer(env, tmp_path)
    s = database.SessionLocal()
    owner = s.query(User).filter(User.email == OWNER).one()
    fremd = StorageObject(object_key="f.bin", tenant_id="fremd", is_public=False, owner_user_id=owner.id,
                          mime_type="application/octet-stream",
                          metadata_json={"tenant_id": "fremd", "private_media": True})
    s.add(fremd)
    s.commit()
    s.add(MediaGrant(object_id=fremd.id, scope="content-post:7", granted_by_user_id=owner.id, granted_via="upload"))
    s.commit()
    fid = fremd.id
    s.close()
    r = c.post(f"/storage/objects/{fid}/grants", headers={**h, "X-On-Behalf-Of": OWNER}, json={"scope": "content-post:8"})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "tenant_not_allowed", r.text
    r = c.delete(f"/storage/objects/{fid}/grants", headers={**h, "X-On-Behalf-Of": OWNER},
                 params={"scope": "content-post:7"})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "tenant_not_allowed", r.text
    assert _grants(fid) == {"content-post:7"}
