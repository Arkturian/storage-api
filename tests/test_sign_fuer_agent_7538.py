"""#7538: cloud-api signs in a person's scope for one of her own agents
(`fuer_agent`). The field only narrows: owned bindings (BESITZ_VIA), no
level or tenant reads, never encrypted, person scopes only."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageObject, TenantAPIKey  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

KEY = "k-cloud"
PERSON = "cloud-user:2"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_SIGN_SECRETS", '{"k1": "' + "x" * 40 + '"}')
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    monkeypatch.delenv("STORAGE_SIGN_PUBLIC_MEDIA", raising=False)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}")
    models.Base.metadata.create_all(eng, tables=[StorageObject.__table__, MediaGrant.__table__, TenantAPIKey.__table__])
    S = sessionmaker(bind=eng)
    s = S()
    # Like cloud-api's key: signs intern and encrypted objects for the portal.
    s.add(TenantAPIKey(api_key=KEY, tenant_id="arkturian", label="cloud-api", is_active=True,
                       sign_tenants="arkturian", may_sign_intern=True, may_sign_encrypted=True))
    priv = {"private_media": True}
    objs = {
        "eigen": StorageObject(object_key="a", tenant_id="arkturian", is_public=False, metadata_json=dict(priv)),
        "nachtrag": StorageObject(object_key="b", tenant_id="arkturian", is_public=False, metadata_json=dict(priv)),
        "geteilt": StorageObject(object_key="c", tenant_id="arkturian", is_public=False, metadata_json=dict(priv)),
        "verschl": StorageObject(object_key="d", tenant_id="arkturian", is_public=False, encrypted=True,
                                 metadata_json=dict(priv)),
        "intern": StorageObject(object_key="e", tenant_id="arkturian", is_public=False,
                                visibility_level="intern", metadata_json={}),
        "ungebunden": StorageObject(object_key="f", tenant_id="arkturian", is_public=False, metadata_json=dict(priv)),
        "oeffentlich": StorageObject(object_key="g", tenant_id="arkturian", is_public=True, metadata_json={}),
        "kundenmandant": StorageObject(object_key="h", tenant_id="arkturian", origin_tenant="kunde",
                                       is_public=False, metadata_json=dict(priv)),
        "herkunft_eigen": StorageObject(object_key="i", tenant_id="arkturian", origin_tenant="arkturian",
                                        is_public=False, metadata_json=dict(priv)),
    }
    s.add_all(objs.values()); s.commit()
    for k, via in (("eigen", "upload"), ("nachtrag", "nachtrag-5585"),
                   ("geteilt", "share-ro:cloud-user:9"), ("verschl", "upload"),
                   ("kundenmandant", "upload"), ("herkunft_eigen", "upload")):
        s.add(MediaGrant(object_id=objs[k].id, scope=PERSON, granted_by_user_id=1, granted_via=via))
    s.commit()
    ids = {k: o.id for k, o in objs.items()}
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    main.app.dependency_overrides[storage_routes.get_current_user] = lambda: SimpleNamespace(id=1)
    try:
        yield TestClient(main.app), ids
    finally:
        main.app.dependency_overrides.clear()


def _post(c, ids, scope=PERSON, **extra):
    if "fuer_agent" in extra:
        extra.setdefault("agent_mandant", "arkturian")
    return c.post("/storage/sign", headers={"X-API-KEY": KEY},
                  json={"tenant": "arkturian", "scope": scope, "ids": list(ids), "ttl": 600, **extra})


def _items(r):
    assert r.status_code == 200, r.text
    return {i["id"]: i for i in r.json()["items"]}


def test_owned_bindings_sign_for_the_agent(env, capsys):
    c, ids = env
    it = _items(_post(c, [ids["eigen"], ids["nachtrag"]], fuer_agent="CloudV2-team"))
    for k in ("eigen", "nachtrag"):
        assert it[ids[k]].get("signed") is True, it[ids[k]]
        assert it[ids[k]].get("fuer_agent") is True
    out = capsys.readouterr().out
    assert f"sign-delegiert key=cloud-api agent='CloudV2-team' mandant='arkturian' scope={PERSON} id={ids['eigen']}" in out


def test_shared_to_the_person_stays_closed_for_her_agent(env):
    """Old state ignored the field: the share binding signed. New: not_granted."""
    c, ids = env
    it = _items(_post(c, [ids["geteilt"]], fuer_agent="CloudV2-team"))
    assert it[ids["geteilt"]].get("error") == "not_granted", it


def test_encrypted_stays_closed_even_for_the_encrypted_key(env):
    c, ids = env
    it = _items(_post(c, [ids["verschl"]], fuer_agent="CloudV2-team"))
    assert it[ids["verschl"]].get("error") == "encrypted_sign_not_allowed", it


def test_no_level_reads_for_the_agent(env):
    c, ids = env
    it = _items(_post(c, [ids["intern"], ids["ungebunden"]], fuer_agent="CloudV2-team",
                      leser_mandanten=["arkturian"]))
    assert it[ids["intern"]].get("error") == "not_granted", it
    assert it[ids["ungebunden"]].get("error") == "not_granted", it


def test_public_stays_bare_and_unmarked(env):
    c, ids = env
    it = _items(_post(c, [ids["oeffentlich"]], fuer_agent="CloudV2-team"))
    assert it[ids["oeffentlich"]]["signed"] is False and "fuer_agent" not in it[ids["oeffentlich"]]


@pytest.mark.parametrize("scope", ["cloud-session:CloudV2-team", "cloud-session-x:4142", "post:12"])
def test_only_person_scopes(env, scope):
    c, ids = env
    r = _post(c, [ids["eigen"]], scope=scope, fuer_agent="CloudV2-team")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "fuer_agent_scope", r.text


@pytest.mark.parametrize("name", ["", "   ", "a\nb", "x" * 101])
def test_agent_name_is_one_printable_line(env, name):
    c, ids = env
    r = _post(c, [ids["eigen"]], fuer_agent=name)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_fuer_agent", r.text


def test_without_field_the_person_reads_as_before(env):
    """The portal path (no fuer_agent) is unchanged: shares, levels and encrypted still sign."""
    c, ids = env
    it = _items(_post(c, [ids["geteilt"], ids["verschl"], ids["intern"]], leser_mandanten=["arkturian"]))
    assert all(it[ids[k]].get("signed") is True for k in ("geteilt", "verschl", "intern")), it
    assert not any("fuer_agent" in v for v in it.values())


def test_only_objects_of_the_agents_tenant(env):
    """Cloud 38027: origin_tenant (else tenant_id) must be the agent's tenant."""
    c, ids = env
    it = _items(_post(c, [ids["kundenmandant"], ids["herkunft_eigen"], ids["eigen"]], fuer_agent="CloudV2-team"))
    assert it[ids["kundenmandant"]].get("error") == "not_granted", it
    assert it[ids["herkunft_eigen"]].get("fuer_agent") is True and it[ids["eigen"]].get("fuer_agent") is True
    it = _items(_post(c, [ids["eigen"], ids["herkunft_eigen"]], fuer_agent="Kunden-Agent", agent_mandant="kunde"))
    assert all(v.get("error") == "not_granted" for v in it.values()), it
    it = _items(_post(c, [ids["kundenmandant"]], fuer_agent="Kunden-Agent", agent_mandant="kunde"))
    assert it[ids["kundenmandant"]].get("fuer_agent") is True


@pytest.mark.parametrize("mandant", [None, "", "  "])
def test_agent_mandant_required(env, mandant):
    c, ids = env
    r = _post(c, [ids["eigen"]], fuer_agent="CloudV2-team", agent_mandant=mandant)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "agent_mandant_fehlt", r.text


META = {"original_filename", "mime_type", "file_size_bytes", "checksum", "width", "height"}


def test_signed_item_carries_the_file_facts(env):
    """GET /objects stays 404 for the agent, so name, type, size and checksum come with the link."""
    c, ids = env
    d = next(main.app.dependency_overrides[get_db]())
    o = d.get(StorageObject, ids["eigen"])
    o.original_filename, o.mime_type, o.file_size_bytes, o.checksum = "plan.zip", "application/zip", 9, "ab"
    d.commit()
    it = _items(_post(c, [ids["eigen"]], fuer_agent="CloudV2-team"))[ids["eigen"]]
    assert set(it["meta"]) == META
    assert (it["meta"]["original_filename"], it["meta"]["mime_type"]) == ("plan.zip", "application/zip")
    assert (it["meta"]["file_size_bytes"], it["meta"]["checksum"]) == (9, "ab")


def test_no_facts_without_a_delegated_signature(env):
    c, ids = env
    it = _items(_post(c, list(ids.values()), fuer_agent="CloudV2-team"))
    assert {i for i, v in it.items() if "meta" in v} == {i for i, v in it.items() if v.get("fuer_agent") is True}
    for k in ("geteilt", "verschl", "intern", "ungebunden", "kundenmandant", "oeffentlich"):
        assert "meta" not in it[ids[k]], k
    it = _items(_post(c, [ids["eigen"], ids["geteilt"]]))
    assert not any("meta" in v for v in it.values()), "the portal path is unchanged"
