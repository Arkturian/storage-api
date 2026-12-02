"""#4830: /storage/kg/health without OPENAI_API_KEY answers "degraded", not a crash.

The route used to import knowledge_graph.pipeline first, which imports
embedding_service, which builds the OpenAI client at import time. Without a
key that raised before the documented degraded branch (0686665), and the
generic handler answered "unhealthy" with the raw SDK text.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
import models  # noqa: E402
from database import get_db  # noqa: E402
from models import TenantAPIKey, User  # noqa: E402

KEY = "k-kg-health-4830"
_KG_MODULES = ("knowledge_graph.pipeline", "knowledge_graph.embedding_service")


class _Store:
    def __init__(self, tenant_id):
        self.collection_name = f"tenant_{tenant_id}_knowledge"

    def count(self):
        return 0


@pytest.fixture
def env(tmp_path, monkeypatch):
    import types

    # The real store needs chromadb/pysqlite3, which the test runner may lack;
    # the route only needs count() and collection_name from it.
    fake = types.ModuleType("knowledge_graph.vector_store")
    fake.get_vector_store = lambda tenant_id=None: _Store(tenant_id)
    monkeypatch.setitem(sys.modules, "knowledge_graph.vector_store", fake)
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    s = S()
    s.add(User(email="kg@example.org", display_name="k", password_hash="", api_key=None, trust_level="user", device_ids=[]))
    s.commit()
    s.add(TenantAPIKey(api_key=KEY, tenant_id="arkturian", label="kg test", is_active=True, acts_as_email="kg@example.org"))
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
        yield TestClient(main.app, raise_server_exceptions=False)
    finally:
        main.app.dependency_overrides.clear()


def test_without_key_the_route_reports_degraded(env, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for name in _KG_MODULES:  # a fresh import, as in a process started without the key
        monkeypatch.delitem(sys.modules, name, raising=False)
    r = env.get("/storage/kg/health", headers={"X-API-KEY": KEY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "degraded", body
    assert body["openai_configured"] is False
    assert body["total_embeddings"] == 0
    assert body["vector_store"] == "tenant_arkturian_knowledge"
    assert "Storage itself" in body["detail"]
    assert "error" not in body


def test_with_key_the_route_stays_healthy(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-4830-not-real")
    for name in _KG_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    r = env.get("/storage/kg/health", headers={"X-API-KEY": KEY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "healthy", body
    assert body["openai_configured"] is True
    assert body["embedding_model"] and body["vector_dimensions"]
    assert body["detail"] is None
