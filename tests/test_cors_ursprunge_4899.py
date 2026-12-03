"""#4899: CORS origins of the storage-api from the Config-API snapshot.

A customer portal under its display name (e.g. agentos.neo-it.net) calls the
storage-api of the instance cross-origin. Without an ACAO header the
portal's preview check of a signed link fails (#4897). The list comes from
storage.cors_ursprunge; with the key it alone decides, without it the old
CORS_ORIGINS applies. A new snapshot takes effect without a restart.
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from storage import config_fakten  # noqa: E402
from storage.config_fakten import Schnappschuss  # noqa: E402

PORTAL = "https://agentos.neo-it.net"
FREMD = "https://boese.example"


def _snap(d, werte, generation=1):
    p = Path(d) / "schnappschuss-storage-api.json"
    p.write_text(json.dumps({"format": 1, "dienst": "storage-api", "generation": generation, "werte": werte}))
    return p


@pytest.fixture
def c(tmp_path, monkeypatch):
    import database
    import models
    from database import get_db
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setenv("STORAGE_CONFIG_FAKTEN_DIR", str(tmp_path))
    monkeypatch.setattr(config_fakten, "_snap", None)
    models._hwm_ready.clear()
    eng = create_engine(f"sqlite:///{tmp_path/'s.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", S)
    monkeypatch.setattr(main, "SessionLocal", S)  # HEAD branch in main.py

    def _db():
        d = S()
        try:
            yield d
        finally:
            d.close()

    main.app.dependency_overrides[get_db] = _db
    try:
        yield TestClient(main.app), tmp_path
    finally:
        main.app.dependency_overrides.clear()


def _acao(r):
    return r.headers.get("access-control-allow-origin")


def test_listed_origin_gets_acao_on_a_media_request(c):
    client, d = c
    _snap(d, {"storage.cors_ursprunge": [PORTAL]})
    r = client.get("/storage/media/999999999", headers={"Origin": PORTAL})
    assert _acao(r) == PORTAL
    assert "origin" in r.headers.get("vary", "").lower()


def test_foreign_origin_gets_no_acao(c):
    client, d = c
    _snap(d, {"storage.cors_ursprunge": [PORTAL]})
    assert _acao(client.get("/storage/media/999999999", headers={"Origin": FREMD})) is None


def test_head_branch_uses_the_same_list(c):
    client, d = c
    _snap(d, {"storage.cors_ursprunge": [PORTAL]})
    assert _acao(client.head("/storage/media/999999999", headers={"Origin": PORTAL})) == PORTAL
    assert _acao(client.head("/storage/media/999999999", headers={"Origin": FREMD})) is None


def test_preflight_follows_the_list(c):
    client, d = c
    _snap(d, {"storage.cors_ursprunge": [PORTAL]})
    pre = {"Access-Control-Request-Method": "GET"}
    ok = client.options("/storage/media/1", headers={"Origin": PORTAL, **pre})
    assert ok.status_code == 200 and _acao(ok) == PORTAL
    bad = client.options("/storage/media/1", headers={"Origin": FREMD, **pre})
    assert bad.status_code == 400 and _acao(bad) is None


def test_snapshot_alone_decides_over_the_old_variable(c, monkeypatch):
    client, d = c
    from config import settings
    monkeypatch.setattr(settings, "CORS_ORIGINS", [FREMD])
    main._CORS._alt = [FREMD]
    try:
        _snap(d, {"storage.cors_ursprunge": [PORTAL]})
        assert _acao(client.get("/storage/media/999999999", headers={"Origin": FREMD})) is None
    finally:
        main._CORS._alt = list(settings.CORS_ORIGINS)


def test_without_the_key_the_old_variable_applies(c):
    client, d = c
    _snap(d, {"funktion.private_konten": "an"})
    alt = main._CORS._alt
    erlaubt = next((o for o in alt if o.startswith("http")), None)
    assert erlaubt is not None
    assert _acao(client.get("/storage/media/999999999", headers={"Origin": erlaubt})) == erlaubt
    assert _acao(client.get("/storage/media/999999999", headers={"Origin": PORTAL})) is None


def test_new_snapshot_takes_effect_without_restart(c):
    client, d = c
    p = _snap(d, {"storage.cors_ursprunge": [FREMD]})
    assert _acao(client.get("/storage/media/999999999", headers={"Origin": PORTAL})) is None
    _snap(d, {"storage.cors_ursprunge": [PORTAL]}, generation=2)
    st = p.stat()
    os.utime(p, (st.st_atime, st.st_mtime + 5))
    assert _acao(client.get("/storage/media/999999999", headers={"Origin": PORTAL})) == PORTAL


@pytest.mark.parametrize("liste,erwartet", [
    ([PORTAL, "http://x.test", "https://Gross.test", "https://a.test/p", "https://a.test:8443", 5], {PORTAL}),
    ("https://agentos.neo-it.net", set()),
    ([], set()),
])
def test_malformed_entries_are_dropped(tmp_path, liste, erwartet):
    p = _snap(tmp_path, {"storage.cors_ursprunge": liste})
    assert config_fakten.cors_ursprunge(Schnappschuss(p)) == frozenset(erwartet)


def test_missing_key_or_snapshot_means_none(tmp_path):
    assert config_fakten.cors_ursprunge(Schnappschuss(tmp_path / "fehlt.json")) is None
    assert config_fakten.cors_ursprunge(Schnappschuss(_snap(tmp_path, {}))) is None
