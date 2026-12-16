import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from public_default_fixture import PUBLIC_DEFAULT_TEST_SHA256  # noqa: E402


@pytest.fixture(autouse=True)
def _public_default_stand_in(monkeypatch):
    """Every test recognises PUBLIC_DEFAULT_TEST as the retired public default (#3969)."""
    from storage import public_default
    monkeypatch.setattr(public_default, "PUBLIC_DEFAULT_SHA256", PUBLIC_DEFAULT_TEST_SHA256)


@pytest.fixture(autouse=True)
def _private_accounts_switch_off(monkeypatch):
    """Projekt 39 N1: tests have no Config snapshot and no auth-api identity,
    where the instance would check (and answer 503). Outside the N1 tests the
    switch is off, as funktion.private_konten=aus on an instance. The N1 tests
    install their own gate."""
    try:
        from storage import privat
    except ImportError:
        return

    async def _never(art, wert):
        raise AssertionError("switch is off; the auth-api must not be asked")

    monkeypatch.setattr(privat, "_tor", privat.PrivatTor(privat.PrivatKonten(_never), lambda: False), raising=False)


@pytest.fixture(autouse=True)
def _ki_worker_present(monkeypatch):
    """#7000: the tests describe an instance with an AI worker, as the core.
    The cases without one switch it off themselves."""
    from config import settings
    monkeypatch.setattr(settings, "STORAGE_KI_ARBEITER", True, raising=False)
