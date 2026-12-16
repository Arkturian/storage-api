"""#6956: an agent of a private account shows a video from "Webseiten-Medien" in
a post, and nothing else. Registration and binding over the real REST paths,
with the gateway's and content-api's keys; only the mount facts are replaced.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import MediaGrant, StorageObject, TenantAPIKey  # noqa: E402
from test_webseiten_medien_7281_n4 import AGENT, TENANT, _binden, _einbinden, _obj, env, medien  # noqa: E402,F401

CONTENT = "k-content-6956"
CHAT = "k-chat-6956"
SRC = f"cloud-session:{AGENT}"
POST = "content-post:7390"


@pytest.fixture
def e(medien):  # noqa: F811
    s = medien["S"]()
    s.add_all([TenantAPIKey(api_key=CONTENT, tenant_id="arkturian", label="content", is_active=True,
                            sign_tenants=f"arkturian,{TENANT}", publish_families="content-post"),
               TenantAPIKey(api_key=CHAT, tenant_id="arkturian", label="chat", is_active=True, route_profile="chat-signer",
                            sign_tenants=f"arkturian,{TENANT}", sign_scopes="chat:*", publish_families="chat")])
    s.commit()
    s.close()
    r = _einbinden(medien)
    assert r.status_code == 200, r.text
    medien["oid"] = r.json()["id"]
    return medien


def _bind(e, oid=None, key=CONTENT, dst=(POST,), **quelle):
    oid = oid or e["oid"]
    body = {"tenant": _obj(e, oid).tenant_id, "object_id": oid, "to_scopes": list(dst),
            **(quelle or {"from_private_agent": SRC})}
    return e["c"].post("/storage/grants/share", json=body, headers={"X-API-KEY": key})


def _refused(e, r, status=403, code="privat_konto", oid=None):
    assert (r.status_code, r.json()["detail"]["code"]) == (status, code), r.text
    s = e["S"]()
    try:
        assert s.query(MediaGrant).filter(MediaGrant.object_id == (oid or e["oid"]),
                                          MediaGrant.scope.like("content-post:%")).count() == 0
    finally:
        s.close()


def _change(e, oid=None, **felder):
    s = e["S"]()
    o = s.get(StorageObject, oid or e["oid"])
    for k, v in felder.items():
        setattr(o, k, v)
    s.commit()
    s.close()


def test_the_registered_video_is_bound_read_only(e):
    r = _bind(e)
    assert r.status_code == 200, r.text
    assert r.json()["shared"] == [POST] and r.json()["file"]["mime_type"] == "video/mp4"
    s = e["S"]()
    via = s.query(MediaGrant.granted_via).filter_by(object_id=e["oid"], scope=POST).scalar()
    s.close()
    assert via == f"share-ro:{SRC}"
    assert _bind(e).json()["already"] == [POST]  # again: nothing new


def _old_file(e):
    """The agent's plain upload from before its account became private."""
    s = e["S"]()
    vorbild = s.get(StorageObject, e["oid"])
    o = StorageObject(object_key="alt.mp4", original_filename="alt.mp4", mime_type="video/mp4", storage_mode="copy",
                      tenant_id=vorbild.tenant_id, origin_tenant=TENANT, owner_user_id=vorbild.owner_user_id,
                      is_public=False, metadata_json={"private_media": True}, file_size_bytes=1, checksum="x", file_url="x")
    s.add(o)
    s.flush()
    s.add(MediaGrant(object_id=o.id, scope=SRC, granted_by_user_id=1, granted_via="upload"))
    s.commit()
    oid = o.id
    s.close()
    return oid


def test_an_old_plain_file_stays_refused(e):
    oid = _old_file(e)
    _refused(e, _bind(e, oid), oid=oid)
    # The same file of an agent that is not private: unchanged.
    assert _bind(e, oid, from_scope=SRC).status_code == 200


@pytest.mark.parametrize("felder", [
    {"zweck": None}, {"zweck": "firmenablage"}, {"mandant": "anderer-kunde"}, {"space_id": "a$anders"}, {"modus": 0o664}])
def test_area_that_lost_its_purpose_or_owner(e, felder):
    _binden(e, **felder)
    _refused(e, _bind(e))


def test_view_moved_to_another_space_of_the_tenant(e):
    e["space"][e["view"]] = "neu"
    _binden(e, space_id="a$neu")
    _refused(e, _bind(e))


@pytest.mark.parametrize("lage", ["not mounted", "writable"])
def test_view_without_proof(e, lage):
    if lage == "writable":
        e["flags"][e["view"]] = 0
    else:
        e["mounts"].clear()
    _refused(e, _bind(e))


@pytest.mark.parametrize("felder", [
    {"is_public": True}, {"metadata_json": {}}, {"mime_type": "image/png"}, {"storage_mode": "copy"},
    {"opencloud_space_id": None}, {"origin_tenant": None}, {"origin_tenant": "anderer-kunde"}, {"encrypted": True}])
def test_object_that_is_no_such_reference(e, felder):
    _change(e, **felder)
    _refused(e, _bind(e))


def test_only_its_own_object(e):
    _refused(e, _bind(e, from_private_agent="cloud-session:Fremder"), code="not_granted")
    s = e["S"]()
    s.add(MediaGrant(object_id=e["oid"], scope="cloud-session:Empfaenger", granted_by_user_id=1, granted_via=f"share:{SRC}"))
    s.commit()
    s.close()
    _refused(e, _bind(e, from_private_agent="cloud-session:Empfaenger"), code="not_own_file")


@pytest.mark.parametrize("aufruf", [
    {"dst": ("chat:5",), "key": CHAT}, {"dst": ("cloud-session:Anderer",)}, {"dst": (POST, "content-post:2")},
    {"from_private_agent": "cloud-user:1"}, {"from_private_agent": SRC, "from_scope": SRC}])
def test_only_one_post_and_one_source(e, aufruf):
    quelle = {k: v for k, v in aufruf.items() if k.startswith("from_")}
    rest = {k: v for k, v in aufruf.items() if not k.startswith("from_")}
    _refused(e, _bind(e, **rest, **quelle), 422, "invalid_source")


def test_unbinding_needs_no_proof(e):
    """It only takes access away, so it works by from_scope even after the area is gone."""
    assert _bind(e).status_code == 200
    e["mounts"].clear()
    r = e["c"].post("/storage/grants/unshare", headers={"X-API-KEY": CONTENT}, json={
        "tenant": _obj(e, e["oid"]).tenant_id, "object_id": e["oid"], "from_scope": SRC, "scopes": [POST]})
    assert r.status_code == 200 and r.json()["revoked"] == [POST], r.text
