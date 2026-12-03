"""#4898: share links keep working under every name of the share host.

Config-API sends storage.freigabe_hosts (all names of the instance's share
host, e.g. files.<portal_fqdn> and files.<display name>). New links still use
storage.freigabe_adresse; a link opened under any listed host gets the share
host redirect form (/<id>/<name>), which is the only path the files vhost
serves. Recognition is no rights gate: token and signature decide.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import test_share_links_3329 as basis  # noqa: E402
from test_share_links_3329 import env  # noqa: E402,F401  (fixture)
from storage import config_fakten  # noqa: E402
from storage.config_fakten import Schnappschuss  # noqa: E402

ALT = "files.portal.test"
NEU = "files.anzeige.test"


def _snap(d, werte):
    p = Path(d) / "schnappschuss-storage-api.json"
    p.write_text(json.dumps({"format": 1, "dienst": "storage-api", "generation": 1, "werte": werte}))
    return p


@pytest.fixture
def fakten(tmp_path, monkeypatch):
    d = tmp_path / "fakten"
    d.mkdir()
    monkeypatch.setenv("STORAGE_CONFIG_FAKTEN_DIR", str(d))
    monkeypatch.setattr(config_fakten, "_snap", None)
    return d


def _open(env, tok, host):
    return env.c.get(f"/storage/s/{tok}", headers={"X-Forwarded-Host": host}, follow_redirects=False)


def test_old_link_opened_under_a_listed_host_stays_on_the_files_path(env, fakten):
    _snap(fakten, {"storage.freigabe_adresse": f"https://{NEU}",
                   "storage.freigabe_hosts": [f"https://{ALT}", f"https://{NEU}"]})
    j = basis._create(env).json()
    assert j["url"].startswith(f"https://{NEU}/s/")  # new links: the base
    tok = basis._token(j["url"])
    for host in (ALT, NEU):
        r = _open(env, tok, host)
        assert r.status_code == 302, host
        assert r.headers["location"].startswith(f"/{env.objs['doc']}/Lohnzettel-doc.pdf?exp="), host


def test_without_the_list_only_the_base_host_is_recognised(env, fakten):
    _snap(fakten, {"storage.freigabe_adresse": f"https://{NEU}"})
    tok = basis._token(basis._create(env).json()["url"])
    assert _open(env, tok, ALT).headers["location"].startswith(f"/storage/media/{env.objs['doc']}?exp=")
    assert _open(env, tok, NEU).headers["location"].startswith(f"/{env.objs['doc']}/")


def test_an_unlisted_host_gets_the_api_form(env, fakten):
    _snap(fakten, {"storage.freigabe_adresse": f"https://{NEU}", "storage.freigabe_hosts": [f"https://{ALT}"]})
    tok = basis._token(basis._create(env).json()["url"])
    assert _open(env, tok, "files.fremd.test").headers["location"].startswith(f"/storage/media/{env.objs['doc']}?exp=")


def test_listed_host_does_not_open_an_unknown_token(env, fakten):
    _snap(fakten, {"storage.freigabe_adresse": f"https://{NEU}", "storage.freigabe_hosts": [f"https://{ALT}"]})
    assert _open(env, "A" * 32, ALT).status_code == 404


@pytest.mark.parametrize("liste", [f"https://{ALT}", [f"https://{ALT}", "http://x.test"], [f"https://{ALT}/s"], [5], None])
def test_malformed_list_recognises_only_the_base(tmp_path, liste):
    p = _snap(tmp_path, {"storage.freigabe_adresse": f"https://{NEU}", "storage.freigabe_hosts": liste})
    assert config_fakten.freigabe_hosts(Schnappschuss(p)) == frozenset({NEU})


def test_list_counts_even_without_a_base(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_SHARE_BASE_URL", "")
    p = _snap(tmp_path, {"storage.freigabe_hosts": [f"https://{ALT}:8443"]})
    assert config_fakten.freigabe_hosts(Schnappschuss(p)) == frozenset({f"{ALT}:8443"})
