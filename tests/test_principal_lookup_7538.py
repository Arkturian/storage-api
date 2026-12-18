"""#7538 (ReviewCodex 38043 M2): POST /storage/principals/lookup schlaegt einen Menschen nur nach.
Nie anlegen, nur volle Dienstschluessel, keine Maschinenkonten, keine Adresse im Journal."""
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
from models import TenantAPIKey, User  # noqa: E402


@pytest.fixture
def env(tmp_path):
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'p.db'}")
    models.Base.metadata.create_all(eng, tables=[User.__table__, TenantAPIKey.__table__])
    S = sessionmaker(bind=eng)
    s = S()
    s.add_all([
        TenantAPIKey(api_key="k-dienst", tenant_id="arkturian", label="cloud-api", is_active=True, is_service=True),
        TenantAPIKey(api_key="k-profil", tenant_id="arkturian", label="ablage", is_active=True, is_service=True,
                     route_profile="personen-ablage"),
        TenantAPIKey(api_key="k-mandant", tenant_id="arkturian", label="mandant", is_active=True),
        User(email="mensch@example.org", display_name="m", password_hash="", api_key="u1", trust_level="user",
             device_ids=[]),
        User(email="arkturian@api", display_name="a", password_hash="", api_key="u2", trust_level="user",
             device_ids=[]),
    ])
    s.commit()
    s.close()

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    try:
        yield TestClient(main.app), S
    finally:
        main.app.dependency_overrides.clear()


def _post(c, email, key="k-dienst"):
    return c.post("/storage/principals/lookup", headers={"X-API-KEY": key}, json={"email": email})


def test_bekannter_mensch(env, capsys):
    c, _ = env
    r = _post(c, " Mensch@Example.org ")
    assert r.status_code == 200 and r.json()["email"] == "mensch@example.org" and r.json()["id"] > 0
    assert "mensch@example.org" not in capsys.readouterr().out


def test_unbekannt_wird_nicht_angelegt(env):
    c, S = env
    r = _post(c, "neu@example.org")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_principal"
    s = S()
    assert s.query(User).filter(User.email == "neu@example.org").count() == 0
    s.close()


def test_maschinenkonto_nicht(env):
    c, _ = env
    assert _post(c, "arkturian@api").status_code == 404


@pytest.mark.parametrize("key", ["k-profil", "k-mandant", "falsch", ""])
def test_nur_volle_dienstschluessel(env, key):
    c, _ = env
    r = _post(c, "mensch@example.org", key)
    erwartet = {"route_profile_denied"} if key == "k-profil" else {"not_a_service_key"}  # Profilsperre greift davor
    assert r.status_code == 403 and r.json()["detail"]["code"] in erwartet, r.text


@pytest.mark.parametrize("email", ["", "ohne-at", "x" * 330 + "@example.org"])
def test_ungueltige_adresse(env, email):
    c, _ = env
    assert _post(c, email).status_code == 422
