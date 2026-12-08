"""#5661: the rundgang profile for the nightly customer walk (Projekt 54/I2).

Private files without expiry as its own machine account, at most one agent
bound, a listing and read-back of its own objects, nothing else. The route
walk over every other route is in test_route_profiles_3631.py.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from models import StorageObject, User  # noqa: E402
from tests.test_route_profiles_3631 import AGENT, OWNER, RUNDGANG, _count, _snapshot, env  # noqa: E402,F401

ACCOUNT = "rundgang.david@api"
CONTEXT = "kundenrundgang-wochenblatt"
H = {"X-API-KEY": RUNDGANG}


def _up(c, headers=None, filename="2026-12-08-kern.json", body=b'{"gruen": true}',
        mime="application/json", **fields):
    data = {"private": "true", "is_public": "false", "ai_mode": "none", "reuse_existing": "false",
            "context": CONTEXT, **fields}
    data = {k: v for k, v in data.items() if v is not None}
    return c.post("/storage/upload", headers={**H, **(headers or {})}, data=data,
                  files={"file": (filename, body, mime)})


def _stored(eng):
    return (_count(eng, "SELECT count(*) FROM storage_objects"), _count(eng, "SELECT count(*) FROM media_grants"))


def _row(eng, oid):
    with eng.connect() as conn:
        return conn.execute(text("SELECT o.is_public, o.tenant_id, u.email, o.metadata_json, o.expires_at "
                                 "FROM storage_objects o JOIN users u ON u.id=o.owner_user_id WHERE o.id=:i"),
                            {"i": oid}).one()


def test_week_entry_is_private_own_and_without_expiry(env):
    c, _, eng = env
    r = _up(c)
    assert r.status_code == 200, r.text
    new = r.json()["id"]
    is_public, tenant, email, md, expires = _row(eng, new)
    assert not is_public and tenant == "david" and email == ACCOUNT
    assert '"private_media": true' in md
    assert expires is None
    assert _count(eng, "SELECT count(*) FROM media_grants WHERE object_id=:o", o=new) == 0


def test_screenshot_is_bound_to_exactly_one_agent(env):
    c, _, eng = env
    r = _up(c, filename="rot-kern-canvas.png", body=b"\x89PNG\r\n\x1a\n", mime="image/png",
            context="kundenrundgang-fehler", grant_scope="cloud-session:CloudV2")
    assert r.status_code == 200, r.text
    new = r.json()["id"]
    assert _count(eng, "SELECT scope FROM media_grants WHERE object_id=:o", o=new) == "cloud-session:CloudV2"
    assert _count(eng, "SELECT count(*) FROM media_grants WHERE object_id=:o", o=new) == 1


def test_same_name_twice_gives_two_entries(env):
    c, _, _ = env
    a, b = _up(c), _up(c)
    assert a.status_code == b.status_code == 200
    assert a.json()["id"] != b.json()["id"]


@pytest.mark.parametrize("fields", [
    {"is_public": "true"}, {"private": "false"}, {"private": None}, {"reuse_existing": None},
    {"reuse_existing": "true"}, {"ttl_hours": "24"}, {"ai_mode": "safety"}, {"ai_mode": "vision"},
    {"analyze": "true"}, {"grant_scope": "cloud-session:A,cloud-session:B"},
    {"grant_scope": "cloud-session-x:A"}, {"grant_scope": "content-post:7"}, {"grant_scope": "agent:A"},
    {"grant_scope": "cloud-session:"}, {"grant_scope": "cloud-session:a b"}, {"grant_scope": " , "},
    {"grant_scope": "cloud-session:" + "x" * 81}, {"owner_email": OWNER}, {"collection_id": "x"},
    {"link_id": "x"}, {"storage_mode": "reference"}, {"reference_path": "/etc/passwd"},
    {"encrypted": "true"}, {"visibility_level": "intern"}, {"metadata_json": "{}"},
])
def test_refuses_everything_beyond_a_private_walk_file(env, fields):
    c, _, eng = env
    assert _up(c, filename="first.json").status_code == 200  # machine account exists from here on
    before = _stored(eng)
    r = _up(c, filename="second.json", **fields)
    assert r.status_code == 403, (fields, r.text)
    assert r.json()["detail"]["code"] == "ingest_upload_refused"
    assert _stored(eng) == before


@pytest.mark.parametrize("header", ["X-On-Behalf-Of", "X-Compute-Focal"])
def test_refuses_extra_headers(env, header):
    c, _, eng = env
    before = _stored(eng)
    r = _up(c, headers={header: OWNER if header == "X-On-Behalf-Of" else "true"})
    assert r.status_code == 403
    assert _stored(eng) == before


@pytest.mark.parametrize("call", ["sign", "delete", "delete_objects", "grant", "share", "share_link", "object"])
def test_named_counter_probes_hit_the_gate(env, call):
    c, oid, eng = env
    own = _up(c).json()["id"]
    before = _snapshot(eng)
    r = {
        "sign": lambda: c.post("/storage/sign", headers=H, json={"tenant": "david", "scope": AGENT,
                                                                 "ids": [own], "ttl": 60}),
        "delete": lambda: c.delete(f"/storage/{own}", headers=H),
        "delete_objects": lambda: c.delete(f"/storage/objects/{own}", headers=H),
        "grant": lambda: c.post(f"/storage/objects/{own}/grants", headers=H, json={"scope": AGENT}),
        "share": lambda: c.post("/storage/grants/share", headers=H,
                                json={"tenant": "david", "object_id": oid, "from_scope": AGENT, "to_scopes": [AGENT]}),
        "share_link": lambda: c.post(f"/storage/objects/{own}/share-link", headers=H, json={}),
        "object": lambda: c.get(f"/storage/objects/{oid}", headers=H),
    }[call]()
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "route_profile_denied"
    assert _snapshot(eng) == before


def _foreign(eng, **kw):
    from sqlalchemy.orm import Session
    with Session(eng) as s:
        owner = s.query(User).filter(User.email == OWNER).one()
        obj = StorageObject(object_key=kw.pop("key"), tenant_id="david", owner_user_id=owner.id,
                            mime_type="application/json", **kw)
        s.add(obj)
        s.commit()
        return obj.id


def test_list_by_context_shows_only_its_own_entries(env):
    c, private_foreign, eng = env
    own = _up(c).json()["id"]
    public_foreign = _foreign(eng, key="p.json", is_public=True, context=CONTEXT,
                              original_filename="p.json", metadata_json={"tenant_id": "david"})
    for params in ({}, {"mine": "false"}, {"context": CONTEXT}, {"context": CONTEXT, "mine": "false"},
                   {"collection_like": "%"}, {"search": "kern"}, {"id": private_foreign}):
        r = c.get("/storage/list", headers=H, params=params)
        assert r.status_code == 200, (params, r.text)
        ids = {o["id"] for o in r.json()["items"]}
        assert ids <= {own}, params
    hit = c.get("/storage/list", headers=H, params={"context": CONTEXT}).json()
    assert [o["id"] for o in hit["items"]] == [own]
    assert public_foreign != own


def test_reads_back_its_own_entry_but_no_foreign_private_file(env):
    c, private_foreign, eng = env
    own = _up(c, body=b'{"lauf": 1}').json()["id"]
    r = c.get(f"/storage/media/{own}", headers=H)
    assert r.status_code == 200, r.text
    assert r.content == b'{"lauf": 1}'
    foreign = c.get(f"/storage/media/{private_foreign}", headers=H)
    assert foreign.status_code in (403, 404), foreign.text
