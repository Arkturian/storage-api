"""Projekt 52: the auth-api's Back-Channel Logout ends the links of a login.

POST /storage/backchannel_logout takes a signed logout_token (OIDC Back-Channel
Logout 1.0), checks it against the issuer's JWKS and ends the link session
sha256_hex("agentos-dateilink:" + sid). Real REST routes (main.app), a key pair
made in the test, discovery and JWKS served by a fake getter, no credentials.
Gegenprobe: red on ca70aef, where the route does not exist.
"""
import base64
import hashlib
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import MediaGrant, StorageObject, TenantAPIKey, User  # noqa: E402
from storage import routes as storage_routes  # noqa: E402

ISS = "https://auth.test.invalid"
JWKS_URI = ISS + "/api/v1/auth/oidc/jwks.json"
SCOPE = "cloud-user:7"
SID_A = "6f1c2b9e-1111-4a2b-9c3d-aaaaaaaaaaaa"
SID_B = "6f1c2b9e-2222-4a2b-9c3d-bbbbbbbbbbbb"
EVENT = {"http://schemas.openid.net/event/backchannel-logout": {}}

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _lt():
    # Imported per test, so the counter-check on the old commit is red per test.
    from storage import logout_token
    return logout_token


def _handle(sid: str) -> str:
    return hashlib.sha256(("agentos-dateilink:" + sid).encode()).hexdigest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwk(key, kid):
    n = key.public_key().public_numbers()
    return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
            "n": _b64(n.n.to_bytes((n.n.bit_length() + 7) // 8, "big")),
            "e": _b64(n.e.to_bytes((n.e.bit_length() + 7) // 8, "big"))}


def _token(claims=None, header=None, key=KEY, drop=(), **extra):
    now = int(time.time())
    c = {"iss": ISS, "aud": "storage-api", "iat": now, "exp": now + 120, "jti": "j-" + str(now),
         "sid": SID_A, "sub": "5b853396", "events": EVENT}
    c.update(claims or {})
    c.update(extra)
    for k in drop:
        c.pop(k, None)
    h = {"typ": "logout+jwt", "alg": "RS256", "kid": "k1"}
    h.update(header or {})
    head = _b64(json.dumps(h).encode())
    body = _b64(json.dumps(c).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (30, 30, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    from storage.service import generic_storage

    monkeypatch.setenv("STORAGE_SIGN_SECRETS", '{"k1": "' + "x" * 40 + '"}')
    monkeypatch.setenv("STORAGE_SIGN_ACTIVE_KID", "k1")
    monkeypatch.setenv("STORAGE_LOGOUT_ISSUER", ISS)
    monkeypatch.delenv("STORAGE_LOGOUT_CLIENT_ID", raising=False)
    up = tmp_path / "up"
    media = up / "media" / "arkturian"
    media.mkdir(parents=True)
    for attr, sub in (("upload_root", ""), ("media_dir", "media"), ("thumbnails_dir", "thumbnails"),
                      ("webview_dir", "webview")):
        p = up / sub if sub else up
        p.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(generic_storage, attr, p)

    calls = []
    jwks = {"keys": [_jwk(KEY, "k1")]}
    discovery = {"issuer": ISS, "jwks_uri": JWKS_URI}

    def get_json(url):
        calls.append(url)
        if url == ISS + "/.well-known/openid-configuration":
            return dict(discovery)
        if url == JWKS_URI:
            return jwks
        raise AssertionError(url)

    LT = _lt()
    monkeypatch.setattr(LT, "_GET_JSON", get_json)
    monkeypatch.setattr(LT, "_shared", None)
    monkeypatch.setattr(LT, "_shared_cfg", None)

    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    owner = User(email="o@x", display_name="o", password_hash="", api_key="ko", trust_level="user", device_ids=[])
    s.add(owner)
    s.add(TenantAPIKey(api_key="k-sign", tenant_id="arkturian", label="cloud", is_active=True, sign_tenants="arkturian"))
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
        yield SimpleNamespace(c=TestClient(main.app), oid=oid, data=data, S=S, calls=calls,
                              jwks=jwks, discovery=discovery)
    finally:
        main.app.dependency_overrides.clear()


def _link(env, sid):
    body = {"tenant": "arkturian", "scope": SCOPE, "ttl": 900, "ids": [env.oid],
            "sitzung": _handle(sid)}
    r = env.c.post("/storage/sign", headers={"X-API-KEY": "k-sign"}, json=body)
    assert r.status_code == 200, r.text
    u = urlsplit(r.json()["items"][0]["url"])
    return f"{u.path}?{u.query}"


def _logout(env, token):
    return env.c.post("/storage/backchannel_logout", data={"logout_token": token})


def test_logout_token_ends_the_links_of_that_login_only(env):
    a, b = _link(env, SID_A), _link(env, SID_B)
    assert env.c.get(a).status_code == 200

    r = _logout(env, _token())
    assert r.status_code == 200, r.text
    assert r.json() == {"sitzung_beendet": True, "neu": True}
    assert r.headers["cache-control"] == "no-store"

    g = env.c.get(a)
    assert g.status_code == 403 and g.json()["detail"]["code"] == "sitzung_beendet"
    assert env.c.head(a).status_code == 403
    assert env.c.get(b).status_code == 200 and env.c.get(b).content == env.data
    # Replay is harmless.
    assert _logout(env, _token()).json() == {"sitzung_beendet": True, "neu": False}


def test_handle_rule_and_no_raw_sid_stored(env):
    h = _lt().sitzung_aus_sid(SID_A)
    assert h == _handle(SID_A)
    assert len(h) == 64
    assert _logout(env, _token()).status_code == 200
    from models import LinkSitzungEnde
    s = env.S()
    try:
        rows = s.query(LinkSitzungEnde).all()
        assert [r.sitzung_hash for r in rows] == [hashlib.sha256(h.encode()).hexdigest()]
        assert SID_A not in (rows[0].durch or "")
    finally:
        s.close()


BAD = {
    "other key": lambda: _token(key=OTHER),
    "alg none": lambda: _token(header={"alg": "none"}),
    "alg HS256": lambda: _token(header={"alg": "HS256"}),
    "no kid": lambda: _token(header={"kid": None}),
    "wrong typ": lambda: _token(header={"typ": "at+jwt"}),
    "wrong iss": lambda: _token(iss="https://evil.invalid"),
    "wrong aud": lambda: _token(aud="content-api"),
    "aud list without us": lambda: _token(aud=["content-api", "opencloud"]),
    "no events": lambda: _token(drop=("events",)),
    "other event": lambda: _token(events={"http://schemas.openid.net/event/other": {}}),
    "event not object": lambda: _token(events={"http://schemas.openid.net/event/backchannel-logout": True}),
    "nonce": lambda: _token(nonce="n"),
    "no sid": lambda: _token(drop=("sid",)),
    "empty sid": lambda: _token(sid=""),
    "no jti": lambda: _token(drop=("jti",)),
    "expired": lambda: _token(exp=int(time.time()) - 600),
    "iat in future": lambda: _token(iat=int(time.time()) + 600),
    "no iat": lambda: _token(drop=("iat",)),
    "no exp": lambda: _token(drop=("exp",)),
    "exp not a number": lambda: _token(exp="morgen"),
    "garbage": lambda: "abc.def.ghi",
    "two parts": lambda: "abc.def",
    "too long": lambda: "a" * 9000,
    "empty": lambda: "",
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_bad_token_is_refused_and_ends_nothing(env, name):
    link = _link(env, SID_A)
    r = _logout(env, BAD[name]())
    assert r.status_code == 400, (name, r.text)
    assert r.json()["error"] == "invalid_request"
    assert r.headers["cache-control"] == "no-store"
    assert env.c.get(link).status_code == 200


def test_missing_form_field_is_400_not_422(env):
    r = env.c.post("/storage/backchannel_logout", data={})
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


def test_aud_as_list_with_us_is_accepted(env):
    assert _logout(env, _token(aud=["opencloud", "storage-api"])).status_code == 200


def test_not_set_up_answers_501(env, monkeypatch):
    monkeypatch.delenv("STORAGE_LOGOUT_ISSUER")
    r = _logout(env, _token())
    assert r.status_code == 501 and r.json()["code"] == "backchannel_nicht_eingerichtet"


def test_discovery_with_another_issuer_fails_closed(env):
    env.discovery["issuer"] = "https://evil.invalid"
    link = _link(env, SID_A)
    r = _logout(env, _token())
    assert r.status_code == 503
    assert env.c.get(link).status_code == 200


def test_unknown_kid_refetches_at_most_once_a_minute(env):
    assert _logout(env, _token()).status_code == 200
    n = len(env.calls)
    for _ in range(5):
        assert _logout(env, _token(header={"kid": "fremd"})).status_code == 400
    assert len(env.calls) - n <= 2  # one discovery + one JWKS read at most


def test_rotated_key_is_picked_up(env):
    LT = _lt()
    quelle_uhr = [1000.0]
    q = LT.JwksQuelle(ISS, get_json=LT._GET_JSON, uhr=lambda: quelle_uhr[0])
    p = LT.LogoutPruefer(ISS, "storage-api", q)
    assert p.sid(_token()) == SID_A
    env.jwks["keys"] = [_jwk(OTHER, "k2")]
    quelle_uhr[0] += LT.JWKS_NEU_FRUEHESTENS_S
    assert p.sid(_token(key=OTHER, header={"kid": "k2"})) == SID_A


def test_no_key_needed_and_none_accepted_instead_of_the_token(env):
    r = env.c.post("/storage/backchannel_logout", headers={"X-API-KEY": "k-sign"}, data={"logout_token": "x"})
    assert r.status_code == 400
