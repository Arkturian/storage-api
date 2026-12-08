"""7038/I3: signed links bound to a portal session stop opening at logout.

The portal loads private files through signed links (up to 15 min). After a
logout the same link kept working until it expired. A signer may now bind its
links to an opaque session handle (`sitzung` on POST /storage/sign, `s` in the
link) and end it with POST /storage/sign/sitzung-ende. Real REST routes
(main.app with all middlewares), no credentials. Gegenprobe: the tests that
use `sitzung` are red on e2dee65.
"""
import io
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
from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

SCOPE = "cloud-user:7"
SITZUNG_A = "A" * 24
SITZUNG_B = "portal-b_" + "b" * 20
SIGN = {"tenant": "arkturian", "scope": SCOPE, "ttl": 900}


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage.service import generic_storage

    monkeypatch.setenv("STORAGE_SIGN_SECRETS", '{"k1": "' + "x" * 40 + '"}')
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    up = tmp_path / "up"
    media = up / "media" / "arkturian"
    media.mkdir(parents=True)
    for attr, sub in (("upload_root", ""), ("media_dir", "media"), ("thumbnails_dir", "thumbnails"),
                      ("webview_dir", "webview")):
        p = up / sub if sub else up
        p.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(generic_storage, attr, p)

    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    owner = User(email="o@x", display_name="o", password_hash="", api_key="ko", trust_level="user", device_ids=[])
    s.add(owner)
    s.add(TenantAPIKey(api_key="k-sign", tenant_id="arkturian", label="cloud", is_active=True, sign_tenants="arkturian"))
    s.add(TenantAPIKey(api_key="k-sign-only", tenant_id="arkturian", label="cloud-sign", is_active=True,
                       sign_tenants="arkturian", sign_only=True))
    s.add(TenantAPIKey(api_key="k-portal-signer", tenant_id="arkturian", label="portal", is_active=True,
                       sign_tenants="arkturian", route_profile="portal-signer"))
    s.add(TenantAPIKey(api_key="k-plain", tenant_id="arkturian", label="plain", is_active=True))
    s.commit()
    data = _png()
    key = f"u{owner.id}_privat.png"
    (media / key).write_bytes(data)
    o = StorageObject(object_key=key, tenant_id="arkturian", owner_user_id=owner.id, is_public=False,
                      original_filename="privat.png", mime_type="image/png", file_size_bytes=len(data),
                      file_url=f"/uploads/storage/media/arkturian/{key}", metadata_json={"private_media": True})
    s.add(o); s.commit()
    s.add(MediaGrant(object_id=o.id, scope=SCOPE, granted_by_user_id=owner.id, granted_via="upload"))
    s.commit()
    oid = o.id
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    monkeypatch.setattr(main, "SessionLocal", S)
    main.app.dependency_overrides[get_db] = _db
    main.app.dependency_overrides[storage_routes.get_current_user] = lambda: SimpleNamespace(id=1, trust_level="user")
    main.app.dependency_overrides[storage_routes.get_current_user_optional] = lambda: None
    main.app.dependency_overrides[storage_routes.get_tenant_id_optional] = lambda: None
    try:
        yield SimpleNamespace(c=TestClient(main.app), oid=oid, data=data, S=S)
    finally:
        main.app.dependency_overrides.clear()


def _link(env, sitzung=None, key="k-sign"):
    body = dict(SIGN, ids=[env.oid])
    if sitzung is not None:
        body["sitzung"] = sitzung
    r = env.c.post("/storage/sign", headers={"X-API-KEY": key}, json=body)
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item.get("signed") is True, item
    u = urlsplit(item["url"])
    return f"{u.path}?{u.query}"


def _end(env, sitzung, key="k-sign", **headers):
    return env.c.post("/storage/sign/sitzung-ende", headers={"X-API-KEY": key, **headers}, json={"sitzung": sitzung})


def _code(r):
    return (r.json().get("detail") or {}).get("code")


def test_bound_link_opens_and_closes_at_session_end(env):
    link = _link(env, SITZUNG_A)
    assert parse_qs(urlsplit(link).query)["s"] == [SITZUNG_A]
    r = env.c.get(link)
    assert r.status_code == 200 and r.content == env.data
    assert env.c.head(link).status_code == 200

    e = _end(env, SITZUNG_A)
    assert e.status_code == 200 and e.json() == {"sitzung_beendet": True, "neu": True}

    r = env.c.get(link)
    assert r.status_code == 403 and _code(r) == "sitzung_beendet"
    assert env.c.head(link).status_code == 403
    assert _end(env, SITZUNG_A).json() == {"sitzung_beendet": True, "neu": False}


def test_other_session_and_unbound_links_stay_open(env):
    a, b, plain = _link(env, SITZUNG_A), _link(env, SITZUNG_B), _link(env)
    assert "s=" not in urlsplit(plain).query
    assert _end(env, SITZUNG_A).status_code == 200
    assert env.c.get(a).status_code == 403
    assert env.c.get(b).status_code == 200 and env.c.get(b).content == env.data
    assert env.c.get(plain).status_code == 200


def test_session_handle_cannot_be_swapped_or_dropped(env):
    link = _link(env, SITZUNG_A)
    swapped = link.replace(f"s={SITZUNG_A}", f"s={SITZUNG_B}")
    dropped = link.replace(f"&s={SITZUNG_A}", "")
    for bad in (swapped, dropped):
        r = env.c.get(bad)
        assert r.status_code == 403 and _code(r) == "invalid_signature"
        assert env.c.head(bad).status_code == 403
    r = env.c.get(link.replace(f"s={SITZUNG_A}", "s=kurz"))
    assert r.status_code == 403 and _code(r) == "invalid_signature"


def test_ended_session_is_not_signed_again(env):
    assert _end(env, SITZUNG_A).status_code == 200
    r = env.c.post("/storage/sign", headers={"X-API-KEY": "k-sign"}, json=dict(SIGN, ids=[env.oid], sitzung=SITZUNG_A))
    assert r.status_code == 403 and _code(r) == "sitzung_beendet"


@pytest.mark.parametrize("bad", ["kurz", "x" * 65, "mit leerzeichen-1234567", "äöü" * 8])
def test_invalid_handle_is_refused(env, bad):
    r = env.c.post("/storage/sign", headers={"X-API-KEY": "k-sign"}, json=dict(SIGN, ids=[env.oid], sitzung=bad))
    assert r.status_code == 422 and _code(r) == "invalid_sitzung"
    r = _end(env, bad)
    assert r.status_code == 422 and _code(r) == "invalid_sitzung"


def test_who_may_end_a_session(env):
    # Without signing rights: no.
    r = _end(env, SITZUNG_A, key="k-plain")
    assert r.status_code == 403 and _code(r) == "sign_not_allowed"
    # Not on behalf of anyone: it is the service's own act.
    r = _end(env, SITZUNG_A, **{"X-On-Behalf-Of": "o@x"})
    assert r.status_code == 400 and _code(r) == "on_behalf_not_allowed"
    # A sign-only key and the portal-signer profile pass their route gates.
    assert _end(env, SITZUNG_A, key="k-sign-only").status_code == 200
    assert _end(env, SITZUNG_B, key="k-portal-signer").status_code == 200
    from models import LinkSitzungEnde
    s = env.S()
    try:
        assert s.query(LinkSitzungEnde).count() == 2
        assert all(len(r.sitzung_hash) == 64 and SITZUNG_A not in r.sitzung_hash for r in s.query(LinkSitzungEnde))
    finally:
        s.close()


def test_sign_only_key_still_refused_elsewhere(env):
    r = env.c.get("/storage/list", headers={"X-API-KEY": "k-sign-only"})
    assert r.status_code == 403 and _code(r) == "sign_only_key"


def test_end_is_kept_as_long_as_a_link_can_live(env):
    from models import LinkSitzungEnde
    from storage import link_sitzung as L
    s = env.S()
    try:
        assert L.beenden(s, SITZUNG_A, "t", now=1000.0) is True
        assert L.beendet(s, SITZUNG_A, now=1000.0 + L.HALTEN_S) is True
        assert L.beendet(s, SITZUNG_A, now=1000.0 + L.HALTEN_S + 1) is False
        # The next end purges rows older than the window.
        assert L.beenden(s, SITZUNG_B, "t", now=1000.0 + L.HALTEN_S + 1) is True
        assert s.query(LinkSitzungEnde).count() == 1
    finally:
        s.close()
    assert L.HALTEN_S >= 900 + 60
