"""#6561: on a customer instance whose nginx lets /storage/media through only
with sig=, /storage/sign must sign public files too (STORAGE_SIGN_PUBLIC_MEDIA=1).
Without the switch the core keeps handing out the stable bare URL."""
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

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
from storage import signing  # noqa: E402

KEY = "k-portal"
SCOPE = "cloud-user:7"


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
    s.add(TenantAPIKey(api_key=KEY, tenant_id="ele", label="portal", is_active=True, sign_tenants="ele"))
    objs = {
        "public": StorageObject(object_key="pub", tenant_id="ele", is_public=True, metadata_json={}),
        "privat": StorageObject(object_key="priv", tenant_id="ele", is_public=False,
                                metadata_json={"private_media": True}),
        "frei": StorageObject(object_key="frei", tenant_id="ele", is_public=False,
                              metadata_json={"private_media": True}),
        "gesperrt": StorageObject(object_key="hit", tenant_id="ele", is_public=True, abuse_status="hit",
                                  metadata_json={}),
        "fremd": StorageObject(object_key="fremd", tenant_id="anders", is_public=True, metadata_json={}),
    }
    s.add_all(objs.values()); s.commit()
    s.add(MediaGrant(object_id=objs["frei"].id, scope=SCOPE, granted_by_user_id=1, granted_via="upload"))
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
        yield TestClient(main.app), ids, monkeypatch
    finally:
        main.app.dependency_overrides.clear()


def _sign(c, ids, ttl=900):
    r = c.post("/storage/sign", headers={"X-API-KEY": KEY},
               json={"tenant": "ele", "scope": SCOPE, "ids": list(ids), "ttl": ttl})
    assert r.status_code == 200, r.text
    return {i["id"]: i for i in r.json()["items"]}


def _valid(oid, url):
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    return signing.verify(oid, int(q["exp"]), q.get("kid"), q.get("sig"), sitzung=q.get("s"))


def test_without_switch_public_stays_bare(env):
    c, ids, _ = env
    it = _sign(c, [ids["public"]])[ids["public"]]
    assert it["signed"] is False and it["public"] is True
    assert urlsplit(it["url"]).query == ""


def test_with_switch_public_is_signed_and_verifies(env):
    c, ids, mp = env
    mp.setenv("STORAGE_SIGN_PUBLIC_MEDIA", "1")
    it = _sign(c, [ids["public"]])[ids["public"]]
    assert it["signed"] is True and it["public"] is True
    assert "sig=" in it["url"] and _valid(ids["public"], it["url"])


def test_with_switch_public_link_is_stable_within_the_minute(env):
    c, ids, mp = env
    mp.setenv("STORAGE_SIGN_PUBLIC_MEDIA", "1")
    a = _sign(c, [ids["public"]])[ids["public"]]["url"]
    b = _sign(c, [ids["public"]])[ids["public"]]["url"]
    assert "sig=" in a and a == b


def test_with_switch_the_other_rules_are_unchanged(env):
    c, ids, mp = env
    mp.setenv("STORAGE_SIGN_PUBLIC_MEDIA", "1")
    out = _sign(c, ids.values())
    assert out[ids["privat"]] == {"id": ids["privat"], "error": "not_granted"}
    assert out[ids["frei"]]["signed"] is True and "public" not in out[ids["frei"]]
    assert out[ids["gesperrt"]]["error"] == "abuse_blocked"
    assert out[ids["fremd"]]["error"] == "wrong_tenant"
