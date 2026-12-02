"""6701/N2: GET /health reports encryption_ready as a bare boolean.

Config measures `storage_kms: bereit` from it. True only when the backend is
configured (backend, key id, recovery key) AND its credential is present;
no value, key id or backend name ever appears in the answer.
"""
import base64
import secrets
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from storage import encryption as E  # noqa: E402

KEY_ID = "kid-6701-n2"


@pytest.fixture
def client(monkeypatch):
    for k in ("STORAGE_ENCRYPTION_BACKEND", "STORAGE_ENCRYPTION_SCW_KEY_ID", "STORAGE_ENCRYPTION_RECOVERY_PUBKEY",
              "STORAGE_ENCRYPTION_ALLOW_TEST_BACKEND", "STORAGE_ENCRYPTION_TEST_KEY", "CREDENTIALS_DIRECTORY"):
        monkeypatch.delenv(k, raising=False)
    return TestClient(main.app)


def _scaleway(monkeypatch, tmp_path, token: str | None):
    _, pub = E.generate_recovery_keypair()
    monkeypatch.setenv("STORAGE_ENCRYPTION_BACKEND", "scaleway")
    monkeypatch.setenv("STORAGE_ENCRYPTION_SCW_KEY_ID", KEY_ID)
    monkeypatch.setenv("STORAGE_ENCRYPTION_RECOVERY_PUBKEY", base64.b64encode(pub).decode())
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    if token is not None:
        (tmp_path / "storage-kms-token").write_text(token)


def test_unconfigured_is_false(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["encryption_ready"] is False


def test_scaleway_with_credential_is_true(client, monkeypatch, tmp_path):
    _scaleway(monkeypatch, tmp_path, "tok-" + secrets.token_hex(8))
    body = client.get("/health").json()
    assert body["encryption_ready"] is True
    assert KEY_ID not in str(body) and "scaleway" not in str(body).lower()


@pytest.mark.parametrize("token", [None, "  \n"])
def test_scaleway_without_credential_is_false(client, monkeypatch, tmp_path, token):
    """ready() alone would say true here; uploads would still get 503."""
    _scaleway(monkeypatch, tmp_path, token)
    assert E.load_config().ready is True
    assert client.get("/health").json()["encryption_ready"] is False


def test_no_kms_call(client, monkeypatch, tmp_path):
    _scaleway(monkeypatch, tmp_path, "tok")
    import httpx

    def boom(*a, **k):
        raise AssertionError("health must not call the KMS")
    monkeypatch.setattr(httpx, "post", boom)
    assert client.get("/health").json()["encryption_ready"] is True
