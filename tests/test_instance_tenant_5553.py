"""#5553: the instance tenant (DEFAULT_TENANT_ID) exists in `tenants` after start.

On ele all objects and keys carried tenant `ele`, but the row in `tenants`
was missing, so the customer run's `service_keys.py create --tenant ele`
was refused with tenant_unknown. Driven through the bootstrap that runs at
start and the real command line entry point.
"""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import models  # noqa: E402
import tenancy.config as tc  # noqa: E402
from models import Tenant, TenantAPIKey  # noqa: E402
from scripts import service_keys as cli  # noqa: E402

VAR = "STORAGE_SERVICE_API_KEY"


@pytest.fixture
def ele_db(tmp_path, monkeypatch):
    """State as read on ele: keys and objects under `ele`, no `ele` row in tenants."""
    eng = create_engine(f"sqlite:///{tmp_path/'ele.db'}")
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    s = S()
    s.add(TenantAPIKey(api_key="k-ele-hand-5553-xxxxxxxxxxxx", tenant_id="ele",
                       label="comm-api sign-only", is_active=True))
    s.commit()
    s.close()
    monkeypatch.setattr(tc, "SessionLocal", S)
    return S


def _create(S, tmp_path):
    buf = io.StringIO()
    rc = cli.main(["create", "--profile", "portal-dienst", "--tenant", "ele", "--label", "cloud-api",
                   "--env-file", str(tmp_path / "cloud-api-dienst.env"), "--var", VAR],
                  session_factory=S, out=buf)
    return rc, json.loads(buf.getvalue().splitlines()[-1])


def _tenants(S):
    s = S()
    try:
        return {t.id: bool(t.is_system) for t in s.query(Tenant).all()}
    finally:
        s.close()


def test_bootstrap_creates_the_instance_tenant(ele_db, monkeypatch):
    monkeypatch.setattr(tc, "DEFAULT_TENANT_ID", "ele")
    tc.bootstrap_tenant_registry()
    assert _tenants(ele_db) == {"arkturian": True, "oneal": True, "ele": False}


def test_customer_run_creates_the_key_after_start(ele_db, monkeypatch, tmp_path):
    monkeypatch.setattr(tc, "DEFAULT_TENANT_ID", "ele")
    tc.bootstrap_tenant_registry()
    rc, res = _create(ele_db, tmp_path)
    assert rc == 0 and res["action"] == "created", res


def test_unknown_tenant_still_refused_without_bootstrap(ele_db, tmp_path):
    # The command itself stays strict: it never creates a tenant.
    rc, res = _create(ele_db, tmp_path)
    assert rc == 2 and res["code"] == "tenant_unknown"
    assert "ele" not in _tenants(ele_db)


def test_unset_default_adds_no_tenant(ele_db, monkeypatch):
    monkeypatch.setattr(tc, "DEFAULT_TENANT_ID", "arkturian")
    tc.bootstrap_tenant_registry()
    tc.bootstrap_tenant_registry()
    assert _tenants(ele_db) == {"arkturian": True, "oneal": True}


def test_existing_row_is_left_as_it_is(ele_db, monkeypatch):
    s = ele_db()
    s.add(Tenant(id="ele", display_name="ELE GmbH", is_active=True, is_system=False))
    s.commit()
    s.close()
    monkeypatch.setattr(tc, "DEFAULT_TENANT_ID", "ele")
    tc.bootstrap_tenant_registry()
    s = ele_db()
    t = s.query(Tenant).filter(Tenant.id == "ele").one()
    assert t.display_name == "ELE GmbH" and t.is_system is False
    s.close()
