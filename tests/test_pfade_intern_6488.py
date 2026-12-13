"""#6488: a public file is public, the folder it lies in is not.

Old: anonymous callers read the absolute path on this host (account folders,
later the customers' Drive folders) in the object details and the list.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_referenz_hls_7281_i7 import KUNDE, TENANT, _set, env  # noqa: E402,F401





@pytest.fixture
def oeffentlich(env):  # noqa: F811
    p = env["view"] / "Privater Ordner" / "bild.txt"
    p.parent.mkdir()
    p.write_text("hallo")
    r = env["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE}, data={
        "storage_mode": "reference", "reference_path": str(p), "original_filename": "bild.txt",
        "is_public": "true", "ai_mode": "none", "reuse_existing": "false"})
    assert r.status_code == 200, r.text
    oid = r.json()["id"]
    _set(env, oid, ai_context_metadata={"source": "opencloud", "binding": "kunde67-homepage",
                                        "file_path": "Privater Ordner/bild.txt", "focal_point": [1, 2]},
         upstream_name="studio-fotos")
    env.update(oid=oid, pfad=str(p))
    return env


def _sauber(d, e):
    assert d["reference_path"] is None and d["upstream_name"] is None
    assert d["ai_context_metadata"] == {"source": "opencloud", "focal_point": [1, 2]}
    assert "Privater Ordner" not in str(d) and "kunde67-homepage" not in str(d)


def test_anonymous_details_and_public_view_name_no_path(oeffentlich):
    c, oid = oeffentlich["c"], oeffentlich["oid"]
    for url in (f"/storage/objects/{oid}", f"/storage/objects/{oid}/public"):
        r = c.get(url)
        assert r.status_code == 200, r.text
        _sauber(r.json(), oeffentlich)


def test_anonymous_list_names_no_path(oeffentlich):
    r = oeffentlich["c"].get("/storage/list", params={"tenant": TENANT})
    items = [i for i in r.json()["items"] if i["id"] == oeffentlich["oid"]]
    assert len(items) == 1, r.text
    _sauber(items[0], oeffentlich)


def test_owner_key_still_reads_the_path(oeffentlich):
    r = oeffentlich["c"].get(f"/storage/objects/{oeffentlich['oid']}", headers={"X-API-KEY": KUNDE})
    assert r.status_code == 200 and r.json()["reference_path"] == oeffentlich["pfad"]


def test_relative_label_stays(oeffentlich):
    _set(oeffentlich, oeffentlich["oid"], storage_mode="copy", reference_path="Werke/1.jpg")
    r = oeffentlich["c"].get(f"/storage/objects/{oeffentlich['oid']}")
    assert r.json()["reference_path"] == "Werke/1.jpg"


def test_key_of_another_tenant_reads_no_path(oeffentlich):
    _set(oeffentlich, oeffentlich["oid"], tenant_id="anderer-mandant", owner_user_id=99999)
    r = oeffentlich["c"].get(f"/storage/objects/{oeffentlich['oid']}", headers={"X-API-KEY": KUNDE})
    assert r.status_code == 200, r.text
    _sauber(r.json(), oeffentlich)
