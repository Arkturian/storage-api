"""#5584: the instance admin transfers ownership of existing objects.

POST /admin/storage/eigentum, real REST route (main.app, all middlewares), the
auth-api replaced by a stand-in. IDs, grants and metadata stay; every change is
logged. Gegenprobe: red on the commit before, where the route does not exist.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402

MASTER = "k-master-5584"
ADMIN = {"X-API-KEY": MASTER}
LINK = "inno4def-uebernahme-5563"
ROUTE = "/admin/storage/eigentum"


class _Unbekannt(Exception):
    pass


def _ziel_fake(calls):
    from storage import eigentum

    async def pruefen(email):
        calls.append(email)
        if email == "privat@cerne.test":
            return True
        if email == "unbekannt@cerne.test":
            raise eigentum.ZielkontoUnbekannt(email)
        if email in ("kaputt@cerne.test", "kaputtquelle@cerne.test"):
            raise eigentum.ZielkontoNichtPruefbar("auth-api http 502")
        if email in ("system@api", "deaktiviert@cerne.test"):  # auth-api: 404
            raise eigentum.ZielkontoUnbekannt(email)
        if email == "privatquelle@cerne.test":
            return True
        return False

    return pruefen


@pytest.fixture
def env(tmp_path, monkeypatch):
    import admin.routes as admin_routes

    from config import settings
    monkeypatch.setattr(settings, "API_KEY", MASTER)
    # Named admin keys serve bots (cascade delete); one is even called "master".
    monkeypatch.setenv("ADMIN_API_KEYS", "swfme:k-bot-5584,master:k-falscher-master")
    calls = []
    monkeypatch.setattr(admin_routes, "_zielkonto", lambda: _ziel_fake(calls), raising=False)

    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    system = User(email="system@api", display_name="system", password_hash="", api_key="k-sys",
                  trust_level="admin", device_ids=[])
    rene = User(email="schon-da@cerne.test", display_name="da", password_hash="", api_key="k-da",
                trust_level="user", device_ids=[])
    s.add_all([system, rene])
    s.add(TenantAPIKey(api_key="k-tenant", tenant_id="cerne", label="t", is_active=True, sign_tenants="cerne"))
    s.commit()
    meta = {"private_media": True}
    objs = [StorageObject(object_key=f"o{i}", tenant_id="cerne", owner_user_id=system.id, is_public=False,
                          link_id=LINK, metadata_json=dict(meta)) for i in range(3)]
    fremd = StorageObject(object_key="f", tenant_id="anderer", owner_user_id=system.id, is_public=False,
                          link_id=LINK, metadata_json=dict(meta))
    enc = StorageObject(object_key="enc_e", tenant_id="cerne", owner_user_id=system.id, is_public=False,
                        link_id="mit-verschluesselt", metadata_json=dict(meta), encrypted=True)
    plain2 = StorageObject(object_key="p2", tenant_id="cerne", owner_user_id=system.id, is_public=False,
                           link_id="mit-verschluesselt", metadata_json=dict(meta))
    pq = User(email="privatquelle@cerne.test", display_name="pq", password_hash="", api_key="k-pq",
              trust_level="user", device_ids=[])
    kq = User(email="kaputtquelle@cerne.test", display_name="kq", password_hash="", api_key="k-kq",
              trust_level="user", device_ids=[])
    weg = User(email="deaktiviert@cerne.test", display_name="w", password_hash="", api_key="k-weg",
               trust_level="user", device_ids=[])
    s.add_all([pq, kq, weg]); s.commit()
    von_privat = StorageObject(object_key="pq1", tenant_id="cerne", owner_user_id=pq.id, is_public=False,
                               link_id="privat-quelle", metadata_json=dict(meta))
    von_kaputt = StorageObject(object_key="kq1", tenant_id="cerne", owner_user_id=kq.id, is_public=False,
                               link_id="kaputt-quelle", metadata_json=dict(meta))
    von_weg = StorageObject(object_key="w1", tenant_id="cerne", owner_user_id=weg.id, is_public=False,
                            link_id="weg-quelle", metadata_json=dict(meta))
    s.add_all(objs + [fremd, enc, plain2, von_privat, von_kaputt, von_weg])
    s.commit()
    for o in objs:
        s.add(MediaGrant(object_id=o.id, scope="cloud-session:Inno4def", granted_by_user_id=system.id,
                         granted_via="upload"))
    s.commit()
    ids = {"cerne": [o.id for o in objs], "fremd": fremd.id, "enc": enc.id, "plain2": plain2.id,
           "system": system.id, "da": rene.id, "von_privat": von_privat.id,
           "von_weg": von_weg.id}
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    try:
        yield type("E", (), {"c": TestClient(main.app), "S": S, "ids": ids, "calls": calls})
    finally:
        main.app.dependency_overrides.clear()


def _owners(env):
    s = env.S()
    try:
        return {o.id: o.owner_user_id for o in s.query(StorageObject).all()}
    finally:
        s.close()


def _log(env):
    s = env.S()
    try:
        return s.query(models.StorageEigentumLog).order_by(models.StorageEigentumLog.object_id).all()
    finally:
        s.close()


def _post(env, headers=ADMIN, **body):
    return env.c.post(ROUTE, headers=headers, json=body)


def test_transfer_by_link_keeps_ids_grants_and_metadata(env):
    before = _owners(env)
    r = _post(env, tenant="cerne", owner_email="Rene@Cerne.test", link_id=LINK, grund="#5563")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["uebertragen"] == 3 and j["benutzer_angelegt"] is True and j["owner_email"] == "rene@cerne.test"
    after = _owners(env)
    for oid in env.ids["cerne"]:
        assert after[oid] == j["owner_user_id"] != before[oid]
    # Other tenant, other link: untouched.
    for k in ("fremd", "enc", "plain2"):
        assert after[env.ids[k]] == before[env.ids[k]]
    s = env.S()
    try:
        for o in s.query(StorageObject).filter(StorageObject.id.in_(env.ids["cerne"])):
            assert o.metadata_json == {"private_media": True} and o.is_public is False
        grants = {(g.object_id, g.scope) for g in s.query(MediaGrant)}
        assert grants == {(oid, "cloud-session:Inno4def") for oid in env.ids["cerne"]}
        neu = s.get(User, j["owner_user_id"])
        assert neu.trust_level == "user" and neu.password_hash == "" and neu.api_key not in ("", None)
    finally:
        s.close()
    log = _log(env)
    assert [(x.object_id, x.alt_owner_id, x.alt_owner_email, x.neu_owner_email, x.durch, x.grund, x.tenant_id)
            for x in log] == [(oid, env.ids["system"], "system@api", "rene@cerne.test", "master", "#5563",
                               "cerne") for oid in env.ids["cerne"]]
    # system@api is storage's own machine account: never asked.
    assert env.calls == ["rene@cerne.test"]


def test_second_call_changes_nothing(env):
    assert _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id=LINK).status_code == 200
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id=LINK)
    assert r.status_code == 200
    assert r.json()["uebertragen"] == 0 and sorted(r.json()["unveraendert"]) == env.ids["cerne"]
    assert r.json()["benutzer_angelegt"] is False
    assert len(_log(env)) == 3


def test_existing_user_is_reused(env):
    r = _post(env, tenant="cerne", owner_email="schon-da@cerne.test", ids=env.ids["cerne"][:1])
    assert r.status_code == 200 and r.json()["owner_user_id"] == env.ids["da"]
    assert r.json()["benutzer_angelegt"] is False


def test_ids_are_all_or_nothing_and_tenant_bound(env):
    before = _owners(env)
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", ids=env.ids["cerne"] + [env.ids["fremd"], 999999])
    assert r.status_code == 404 and r.json()["detail"]["code"] == "objekte_fehlen"
    assert r.json()["detail"]["fehlend"] == sorted([env.ids["fremd"], 999999])
    assert _owners(env) == before and _log(env) == []


def test_dry_run_changes_nothing(env):
    before = _owners(env)
    s = env.S()
    n_users = s.query(User).count()
    s.close()
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id=LINK, dry_run=True)
    assert r.status_code == 200 and r.json()["dry_run"] is True and r.json()["uebertragen"] == 3
    assert r.json()["owner_user_id"] is None and r.json()["benutzer_angelegt"] is True
    assert _owners(env) == before and _log(env) == []
    s = env.S()
    assert s.query(User).count() == n_users
    s.close()


@pytest.mark.parametrize("headers,expect", [({}, 401), ({"X-API-KEY": "k-tenant"}, 401),
                                            ({"X-API-KEY": "falsch"}, 401),
                                            ({"X-API-KEY": "k-bot-5584"}, 403),
                                            ({"X-API-KEY": "k-falscher-master"}, 403)])
def test_only_the_instance_admin_key(env, headers, expect):
    before = _owners(env)
    r = _post(env, headers=headers, tenant="cerne", owner_email="rene@cerne.test", link_id=LINK)
    assert r.status_code == expect
    assert _owners(env) == before and _log(env) == [] and env.calls == []


def test_encrypted_objects_are_never_moved(env):
    before = _owners(env)
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id="mit-verschluesselt")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "verschluesselt_nicht_uebertragbar"
    assert r.json()["detail"]["objekte"] == [env.ids["enc"]]
    assert _owners(env) == before and _log(env) == []


@pytest.mark.parametrize("email,status,code", [
    ("privat@cerne.test", 422, "privat_konto_unverschluesselt"),
    ("unbekannt@cerne.test", 422, "zielkonto_unbekannt"),
    ("kaputt@cerne.test", 503, "zielkonto_nicht_pruefbar"),
])
def test_target_account_is_checked_first(env, email, status, code):
    before = _owners(env)
    s = env.S()
    n_users = s.query(User).count()
    s.close()
    r = _post(env, tenant="cerne", owner_email=email, link_id=LINK)
    assert r.status_code == status and r.json()["detail"]["code"] == code
    assert _owners(env) == before and _log(env) == []
    s = env.S()
    assert s.query(User).count() == n_users
    s.close()


@pytest.mark.parametrize("body,code", [
    ({"link_id": LINK, "ids": [1]}, "auswahl_ungueltig"),
    ({}, "auswahl_ungueltig"),
    ({"link_id": "gibt-es-nicht"}, "keine_objekte"),
    ({"link_id": LINK, "owner_email": "kein-at"}, "invalid_email"),
    ({"link_id": LINK, "tenant": " "}, "tenant_fehlt"),
    ({"ids": list(range(1, 1002))}, "zu_viele_objekte"),
])
def test_bad_requests(env, body, code):
    b = {"tenant": "cerne", "owner_email": "rene@cerne.test", **body}
    r = _post(env, **b)
    assert r.status_code in (404, 422) and r.json()["detail"]["code"] == code
    assert _log(env) == []


def test_dead_admin_router_is_gone():
    import storage.routes as sr
    assert not hasattr(sr, "admin_router")
    assert not hasattr(sr, "transfer_owner_by_link")


def test_auth_api_answers_are_mapped(monkeypatch):
    import asyncio
    import httpx
    from storage import eigentum, service_identity

    class Ident:
        auth_api_base = "https://auth.test.invalid"

        async def token(self):
            return "t"

    monkeypatch.setattr(service_identity, "shared", lambda: Ident())
    answers = {"a@x.test": (200, {"privat": False}), "p@x.test": (200, {"privat": True}),
               "u@x.test": (404, {"detail": "not_found"}), "e@x.test": (500, {}), "b@x.test": (200, {"x": 1})}
    seen = []

    def handler(req):
        seen.append((req.url.path, req.headers.get("authorization")))
        st, body = answers[req.url.params["email"]]
        return httpx.Response(st, json=body)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    pruefen = eigentum.zielkonto_ueber_auth_api()
    run = asyncio.new_event_loop().run_until_complete
    assert run(pruefen("a@x.test")) is False
    assert run(pruefen("p@x.test")) is True
    with pytest.raises(eigentum.ZielkontoUnbekannt):
        run(pruefen("u@x.test"))
    for bad in ("e@x.test", "b@x.test"):
        with pytest.raises(eigentum.ZielkontoNichtPruefbar):
            run(pruefen(bad))
    assert seen[0] == ("/api/v1/auth/users/privat", "Bearer t")


def test_no_service_identity_is_not_checkable(monkeypatch):
    import asyncio
    from storage import eigentum, service_identity

    class Ohne:
        @property
        def auth_api_base(self):
            raise service_identity.ServiceIdentityUnavailable("no token url")

        async def token(self):
            raise service_identity.ServiceIdentityUnavailable("no service identity")

    monkeypatch.setattr(service_identity, "shared", lambda: Ohne())
    with pytest.raises(eigentum.ZielkontoNichtPruefbar):
        asyncio.new_event_loop().run_until_complete(eigentum.zielkonto_ueber_auth_api()("a@x.test"))


def test_objects_of_a_private_owner_never_move(env):
    before = _owners(env)
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id="privat-quelle")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "quelle_privat"
    assert r.json()["detail"]["objekte"] == [env.ids["von_privat"]]
    assert _owners(env) == before and _log(env) == []


def test_previous_owner_not_checkable_stops_everything(env):
    before = _owners(env)
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id="kaputt-quelle")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "quelle_nicht_pruefbar"
    assert _owners(env) == before and _log(env) == []


def test_failure_at_the_nth_object_changes_nothing(env, monkeypatch):
    """Review M2: one transaction. A failure while logging the second object
    leaves every owner, the log and the user table as they were."""
    from storage import eigentum
    echt = eigentum.StorageEigentumLog
    n = {"i": 0}

    def zweites_scheitert(**kw):
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("disk full")
        return echt(**kw)

    monkeypatch.setattr(eigentum, "StorageEigentumLog", zweites_scheitert)
    before = _owners(env)
    s = env.S()
    n_users = s.query(User).count()
    s.close()
    c = TestClient(main.app, raise_server_exceptions=False)
    r = c.post(ROUTE, headers=ADMIN, json={"tenant": "cerne", "owner_email": "rene@cerne.test", "link_id": LINK})
    assert r.status_code == 500 and n["i"] == 2
    assert _owners(env) == before and _log(env) == []
    s = env.S()
    assert s.query(User).count() == n_users
    s.close()


def test_unknown_or_inactive_previous_owner_stops_everything(env):
    """Review H1 of dce8ea8: the auth-api answers 404 also for an inactive
    (perhaps private) account. Only storage's own machine accounts may be
    unknown there."""
    before = _owners(env)
    r = _post(env, tenant="cerne", owner_email="rene@cerne.test", link_id="weg-quelle")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "quelle_unbekannt"
    assert r.json()["detail"]["objekte"] == [env.ids["von_weg"]]
    assert _owners(env) == before and _log(env) == []


def test_machine_accounts_are_storage_own():
    from storage.principals import ist_maschinenkonto
    assert ist_maschinenkonto("system@api") and ist_maschinenkonto("cerne@api")
    assert ist_maschinenkonto("project-uploader.arkturian@api")
    assert not ist_maschinenkonto("rene@cerne.test") and not ist_maschinenkonto(None)
