"""#6554: an upstream on the core itself is reached over plain http, but only
by its literal loopback address (127.0.0.1 or [::1]); every other http base
stays refused. Builds on the fixtures of #6448."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_referenz_hls_7281_i7 import env  # noqa: E402,F401
from test_upstream_6448 import U, _abgleich, _obj, quelle  # noqa: E402,F401


def _basis(e, basis):
    e["conf"].write_text(json.dumps({"basis": basis, "schluessel": str(e["key"]),
                                     "mandant": "kunde67", "besitzer_id": 2}))


@pytest.mark.parametrize("basis,host", [
    ("http://127.0.0.1:8742", "127.0.0.1"),
    ("http://[::1]:8742", "::1"),
])
def test_loopback_http_upstream_is_mirrored(quelle, basis, host):  # noqa: F811
    _basis(quelle, basis)
    i = quelle["dienst"].bild()
    b = _abgleich(quelle)
    assert b.fehler == [] and len(b.angelegt) == 1
    assert {r.url.scheme for r in quelle["dienst"].anfragen} == {"http"}
    assert {r.url.host for r in quelle["dienst"].anfragen} == {host}
    assert all(r.headers["authorization"].startswith("Bearer ") for r in quelle["dienst"].anfragen)
    o = _obj(quelle, id=b.angelegt[0])
    assert o.is_public and o.upstream_asset_id == i


@pytest.mark.parametrize("basis", [
    "http://localhost:8742",          # a name, looked up via /etc/hosts
    "http://127.0.0.2:8742",          # loopback net, but not the literal address
    "http://127.1:8742",              # short form of 127.0.0.1
    "http://10.0.0.5:8742",           # LAN
    "http://188.65.73.164:8742",      # the core's own public address
    "http://fotos-quelle.test",       # any other host
    "http://127.0.0.1.nip.io:8742",   # a name that merely starts like it
    "http://[0:0:0:0:0:0:0:1]:8742",  # long form of ::1
    "http://user@127.0.0.1:8742",     # credentials in the URL
    "http://127.0.0.1:8742/umweg",    # a path
    "http://127.0.0.1:99999",         # a malformed port
    "ftp://127.0.0.1:8742",           # any other scheme
])
def test_other_http_bases_stay_refused(quelle, basis):  # noqa: F811
    _basis(quelle, basis)
    assert U.quellen() == []
    with pytest.raises(U.UpstreamFehler):
        U.lade_quelle(quelle["conf"])


def test_https_is_unchanged(quelle):  # noqa: F811
    q = U.lade_quelle(quelle["conf"])
    assert q.basis == "https://fotos-quelle.test"
