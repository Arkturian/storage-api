"""#4754: the share host base comes from the Config-API snapshot
(storage.freigabe_adresse), else from STORAGE_SHARE_BASE_URL (env_alt).

Config-API never sends "": without a value the key is missing and the old
variable keeps applying. A malformed value is a Config-API error and turns
the share host off instead of pointing links at a wrong host.
"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storage import config_fakten  # noqa: E402
from storage.config_fakten import Schnappschuss, freigabe_adresse  # noqa: E402

ENV = "https://files.alt.test"


def _snap(tmp_path, werte, generation=1):
    p = tmp_path / "schnappschuss-storage-api.json"
    p.write_text(json.dumps({"format": 1, "dienst": "storage-api", "generation": generation, "werte": werte}))
    return p


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("STORAGE_SHARE_BASE_URL", ENV + "/")
    monkeypatch.setenv("STORAGE_CONFIG_FAKTEN_DIR", str(tmp_path))
    monkeypatch.setattr(config_fakten, "_snap", None)
    return tmp_path


def test_value_from_snapshot_wins_over_env(env):
    _snap(env, {"storage.freigabe_adresse": "https://files.kunde.test"})
    assert freigabe_adresse() == "https://files.kunde.test"


def test_missing_key_falls_back_to_env_without_trailing_slash(env):
    _snap(env, {"funktion.private_konten": "an"})
    assert freigabe_adresse() == ENV


def test_no_snapshot_falls_back_to_env(env):
    assert freigabe_adresse() == ENV


def test_empty_env_and_no_key_means_off(env, monkeypatch):
    monkeypatch.setenv("STORAGE_SHARE_BASE_URL", "")
    _snap(env, {})
    assert freigabe_adresse() == ""


@pytest.mark.parametrize("wert", ["", "http://files.kunde.test", "https://files.kunde.test/",
                                  "https://files.kunde.test/s", "https://files", "https://Files.Kunde.test",
                                  "https://files.kunde.test?x=1", "https://user@files.kunde.test", 5, None])
def test_malformed_value_turns_the_share_host_off(env, wert):
    _snap(env, {"storage.freigabe_adresse": wert})
    assert freigabe_adresse() == ""


def test_port_is_allowed(env):
    _snap(env, {"storage.freigabe_adresse": "https://files.kunde.test:8443"})
    assert freigabe_adresse() == "https://files.kunde.test:8443"


def test_new_generation_is_read_without_restart(env):
    p = _snap(env, {"storage.freigabe_adresse": "https://files.eins.test"})
    assert freigabe_adresse() == "https://files.eins.test"
    _snap(env, {"storage.freigabe_adresse": "https://files.zwei.test"}, generation=2)
    st = p.stat()
    os.utime(p, (st.st_atime, st.st_mtime + 5))
    assert freigabe_adresse() == "https://files.zwei.test"


def test_explicit_snapshot_argument(tmp_path, monkeypatch):
    monkeypatch.delenv("STORAGE_SHARE_BASE_URL", raising=False)
    p = _snap(tmp_path, {"storage.freigabe_adresse": "https://files.arg.test"})
    assert freigabe_adresse(Schnappschuss(p)) == "https://files.arg.test"


def test_share_url_uses_the_snapshot(env):
    from storage.url_builder import build_share_url
    _snap(env, {"storage.freigabe_adresse": "https://files.kunde.test"})
    assert build_share_url(7, "a b.pdf", True) == "https://files.kunde.test/7/a-b.pdf"
    assert build_share_url(7, "a.pdf", False) is None


def test_share_links_use_the_snapshot(env):
    from storage.share_links import _is_share_host, _share_base
    _snap(env, {"storage.freigabe_adresse": "https://files.kunde.test"})
    req = SimpleNamespace(base_url="https://api.kunde.test/", headers={"host": "files.kunde.test"})
    assert _share_base(req) == "https://files.kunde.test/s"
    assert _is_share_host(req) is True
    assert _is_share_host(SimpleNamespace(headers={"host": "files.alt.test"})) is False
