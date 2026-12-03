"""Projekt 39 N1: who owns an upload, and is that owner private."""
import asyncio

import pytest

from storage.privat import PrivatKonten, PrivatStatusUnbekannt, inhaber_aus_scopes


def run(coro):
    return asyncio.run(coro)


def test_scopes_name_agents_and_people():
    emails = {7: "inhaberin@example.org"}
    got = inhaber_aus_scopes(
        ["cloud-session:Iris", "cloud-session-x:" + "Zoë".encode().hex(), "cloud-user:7", "comm-message:42", "chat:3"],
        emails.get)
    assert got == [("agent", "Iris"), ("agent", "Zoë"), ("email", "inhaberin@example.org")]


@pytest.mark.parametrize("scope", ["cloud-session-x:hab12", "cloud-user:99", "cloud-user:abc"])
def test_unresolvable_owner_is_unknown(scope):
    with pytest.raises(PrivatStatusUnbekannt):
        inhaber_aus_scopes([scope], {}.get)


def test_one_private_owner_makes_the_upload_private():
    async def abfrage(art, wert):
        return wert == "Privat"
    pk = PrivatKonten(abfrage)
    assert run(pk.upload_privat([("agent", "Offen"), ("agent", "Privat")])) is True
    assert run(pk.upload_privat([("agent", "Offen")])) is False
    assert run(pk.upload_privat([])) is False


def test_private_is_cached_until_ttl_and_unknown_is_not():
    calls = []
    now = [0.0]
    fail = [False]

    async def abfrage(art, wert):
        calls.append(wert)
        if fail[0]:
            raise PrivatStatusUnbekannt("down")
        return True
    pk = PrivatKonten(abfrage, ttl=60, uhr=lambda: now[0])
    assert run(pk.ist_privat("agent", "A")) is True
    assert run(pk.ist_privat("agent", "A")) is True
    assert calls == ["A"]
    now[0] = 61
    fail[0] = True
    with pytest.raises(PrivatStatusUnbekannt):
        run(pk.ist_privat("agent", "A"))
    with pytest.raises(PrivatStatusUnbekannt):
        run(pk.ist_privat("agent", "A"))
    assert calls == ["A", "A", "A"]


def test_not_private_is_never_cached_4868():
    """#4868: an account that turns private inside the TTL is private on the very
    next question, with the clock standing still and a "not private" answer
    already given."""
    calls = []
    privat = {"A": False}
    now = [0.0]

    async def abfrage(art, wert):
        calls.append(wert)
        return privat[wert]
    pk = PrivatKonten(abfrage, ttl=60, uhr=lambda: now[0])
    assert run(pk.ist_privat("agent", "A")) is False
    privat["A"] = True
    now[0] = 1.0
    assert run(pk.ist_privat("agent", "A")) is True
    assert calls == ["A", "A"]


def test_open_account_is_asked_each_time_and_stays_open_4868():
    calls = []

    async def abfrage(art, wert):
        calls.append(wert)
        return False
    pk = PrivatKonten(abfrage, ttl=60, uhr=lambda: 0.0)
    assert run(pk.ist_privat("agent", "Offen")) is False
    assert run(pk.ist_privat("agent", "Offen")) is False
    assert calls == ["Offen", "Offen"]


def test_private_to_open_keeps_encrypting_until_ttl_4868():
    """The safe direction: a cached "private" may encrypt once too often."""
    privat = {"A": True}
    now = [0.0]

    async def abfrage(art, wert):
        return privat[wert]
    pk = PrivatKonten(abfrage, ttl=60, uhr=lambda: now[0])
    assert run(pk.ist_privat("agent", "A")) is True
    privat["A"] = False
    now[0] = 30.0
    assert run(pk.ist_privat("agent", "A")) is True
    now[0] = 61.0
    assert run(pk.ist_privat("agent", "A")) is False


def test_email_is_compared_case_insensitive():
    seen = []

    async def abfrage(art, wert):
        seen.append((art, wert))
        return True
    pk = PrivatKonten(abfrage)
    run(pk.ist_privat("email", " Inhaberin@Example.org "))
    run(pk.ist_privat("email", "inhaberin@example.org"))
    assert seen == [("email", "inhaberin@example.org")]
