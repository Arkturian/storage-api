"""#6788: replacing the bytes of a file that a machine account owns. The auth-api
knows no system@api and answers 404, so every such replace ended in 503. Whose
file it is say its bindings. Real REST path; the fake auth-api answers 404 for
every account it does not know, like the real one.
"""
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import MediaGrant, StorageObject, User  # noqa: E402
from test_privat_upload_6701_n1 import (OPEN_KEY, OPEN_PERSON, OWNER_KEY, PRIVATE_AGENT,  # noqa: E402,F401
                                        PRIVATE_PERSON, PUBLIC_DEFAULT_TEST, _bytes_on_disk_contain, _post, env)

NEW = b"neuer Inhalt, gut erkennbar\n" * 50
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SYSTEM = {"X-API-KEY": PUBLIC_DEFAULT_TEST}
OPEN_AGENT = "OffenerAgent"


@pytest.fixture
def e(env, monkeypatch):  # noqa: F811
    from storage import privat as P
    bekannt = {PRIVATE_PERSON, PRIVATE_AGENT, OPEN_PERSON, OPEN_AGENT}

    async def auth_api(art, wert):
        env.asked.append((art, wert))
        if env.state.down or wert not in bekannt:
            raise P.PrivatStatusUnbekannt("auth-api http 503" if env.state.down else "auth-api http 404")
        return wert in env.state.privat

    monkeypatch.setattr(P, "_tor", P.PrivatTor(P.PrivatKonten(auth_api), lambda: env.state.schalter))
    return env


def _datei(e, *bindungen, besitzer="system@api"):
    """A plain object of `besitzer`, bound as given: (scope, granted_via)."""
    e.state.schalter = False
    oid = _post(e, SYSTEM).json()["id"]
    e.state.schalter = True
    s = e.S()
    uid = s.query(User.id).filter(User.email == besitzer).scalar()
    s.get(StorageObject, oid).owner_user_id = uid
    for scope, via in bindungen:
        s.add(MediaGrant(object_id=oid, scope=scope, granted_by_user_id=uid, granted_via=via))
    s.commit()
    s.close()
    e.asked.clear()
    return oid


def _user_scope(e, email):
    s = e.S()
    try:
        return f"cloud-user:{s.query(User.id).filter(User.email == email).scalar()}"
    finally:
        s.close()


def _ersetzen(e, oid, headers=SYSTEM):
    return e.c.put(f"/storage/files/{oid}", headers=headers, files={"file": ("x.bin", NEW, "application/octet-stream")})


def _bild(e, oid, headers=SYSTEM):
    return e.c.post(f"/storage/objects/{oid}/replace-image", headers=headers, files={"file": ("b.png", PNG, "image/png")})


def _abgelehnt(e, r, status, code):
    assert r.status_code == status, r.text
    assert r.json()["detail"]["code"] == code
    assert not _bytes_on_disk_contain(e, NEW[:60])


def test_file_of_a_machine_account_without_holder_is_replaced(e):
    oid = _datei(e)
    r = _ersetzen(e, oid)
    assert r.status_code == 200, r.text
    assert _bytes_on_disk_contain(e, NEW[:60]) and e.asked == []
    assert _bild(e, _datei(e)).status_code == 200


def test_file_of_an_open_agent_behind_the_gateway_is_replaced(e):
    oid = _datei(e, (f"cloud-session:{OPEN_AGENT}", "upload"), ("content-post:7", "admin"))
    assert _ersetzen(e, oid).status_code == 200
    assert e.asked == [("agent", OPEN_AGENT)]


@pytest.mark.parametrize("art", ["agent", "agent-x", "person", "nachtrag", "backfill"])
def test_file_of_a_private_holder_behind_a_machine_account_is_refused(e, art):
    scope, via = {
        "agent": (f"cloud-session:{PRIVATE_AGENT}", "upload"),
        "agent-x": ("cloud-session-x:" + PRIVATE_AGENT.encode().hex(), "upload"),
        "person": (_user_scope(e, PRIVATE_PERSON), "upload"),
        "nachtrag": (_user_scope(e, PRIVATE_PERSON), "nachtrag-5585"),
        "backfill": (f"cloud-session:{PRIVATE_AGENT}", "backfill-3030-cloudworker-map"),
    }[art]
    oid = _datei(e, (f"cloud-session:{OPEN_AGENT}", "upload"), (scope, via))
    _abgelehnt(e, _ersetzen(e, oid), 422, "privat_konto_unverschluesselt")
    _abgelehnt(e, _bild(e, oid), 422, "privat_konto_unverschluesselt")


def test_a_mere_share_to_a_private_agent_does_not_block(e):
    oid = _datei(e, (f"cloud-session:{OPEN_AGENT}", "upload"),
                 (f"cloud-session:{PRIVATE_AGENT}", f"share-ro:cloud-session:{OPEN_AGENT}"))
    assert _ersetzen(e, oid).status_code == 200


def test_unknown_holder_or_auth_api_down_stores_nothing(e):
    _abgelehnt(e, _ersetzen(e, _datei(e, ("cloud-session:GeloeschterAgent", "upload"))), 503, "privat_status_unbekannt")
    _abgelehnt(e, _ersetzen(e, _datei(e, ("cloud-user:999999", "upload"))), 503, "privat_status_unbekannt")
    oid = _datei(e, (f"cloud-session:{OPEN_AGENT}", "upload"))
    e.state.down = True
    _abgelehnt(e, _ersetzen(e, oid), 503, "privat_status_unbekannt")


def test_human_owner_decides_as_before(e):
    kopf = {"X-API-KEY": OPEN_KEY}
    oid = _datei(e, ("cloud-session:GeloeschterAgent", "upload"), besitzer=OPEN_PERSON)
    assert _ersetzen(e, oid, kopf).status_code == 200 and e.asked == [("email", OPEN_PERSON)]
    oid = _datei(e, besitzer=PRIVATE_PERSON)
    r = _ersetzen(e, oid, {"X-API-KEY": OWNER_KEY})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "privat_konto_unverschluesselt"
