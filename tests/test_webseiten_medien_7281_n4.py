"""Projekt 67 / N4 (#6762): an agent of a private account may register a video
from the Drive area "Webseiten-Medien" in place, and nothing else.

Real REST path through main.app with the MCP gateway's key, as
assets_register_reference calls it (grant_scope of the agent, X-Caller-Tenant).
Only the auth-api question and the facts of the mount (mount point, space id
attribute, read-only flag) are replaced; no credentials.
"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import StorageObject, User  # noqa: E402
from test_referenz_hls_7281_i7 import GATEWAY, TENANT, _obj, _video, env  # noqa: E402,F401

AGENT = "PrivatAgent"
ZWECK = "webseiten-medien"


@pytest.fixture
def medien(env, monkeypatch):  # noqa: F811
    from storage import privat as P
    from storage import referenz_wurzeln as W

    async def auth_api(art, wert):
        return wert in {AGENT, "privat@example.org"}

    monkeypatch.setattr(P, "_tor", P.PrivatTor(P.PrivatKonten(auth_api), lambda: True))
    monkeypatch.setenv("OPENCLOUD_VIEWS_ROOT", str(env["views"]))
    owners = env["tmp"] / "opencloud-views.d"
    owners.mkdir()
    monkeypatch.setenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR", str(owners))
    monkeypatch.setattr(W, "_VERTRAUTE_UIDS", frozenset({os.getuid()}))
    echt = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda p: Path(p) in env["mounts"] or echt(p))
    env["mounts"] = {env["view"]}
    from storage import opencloud
    env["space"] = {env["view"]: "b"}
    monkeypatch.setattr(opencloud, "space_id", lambda root: env["space"].get(Path(root)))
    echt_statvfs = os.statvfs
    env["flags"] = {env["view"]: os.ST_RDONLY}

    def statvfs(p):
        flag = env["flags"].get(Path(p)) if isinstance(p, (str, os.PathLike)) else None
        if isinstance(flag, OSError):
            raise flag
        return echt_statvfs(p) if flag is None else SimpleNamespace(f_flag=flag)

    monkeypatch.setattr(os, "statvfs", statvfs)
    env["owners"] = owners
    _binden(env)
    env["film"] = env["view"] / "Videos" / "film.mp4"
    _video(env["film"])
    s = env["S"]()
    s.add(User(email="privat@example.org", display_name="p", password_hash="", api_key="k-priv-n4",
               trust_level="user", device_ids=[]))
    s.commit()
    s.close()
    return env


def _binden(e, modus=0o644, **felder):
    daten = {"mandant": TENANT, "space_id": "a$b", "sicht": str(e["view"]), "zweck": ZWECK, **felder}
    datei = e["owners"] / f"{e['view'].name}.json"
    datei.write_text(json.dumps({k: v for k, v in daten.items() if v is not None}), encoding="utf-8")
    datei.chmod(modus)
    return datei


def _einbinden(e, pfad=None, agent=AGENT, mandant=TENANT, **extra):
    pfad = pfad or e["film"]
    data = {"storage_mode": "reference", "reference_path": str(pfad), "original_filename": Path(pfad).name,
            "is_public": "false", "private": "true", "ai_mode": "none", "reuse_existing": "false",
            "grant_scope": f"cloud-session:{agent}"}
    data.update(extra)
    kopf = {"X-API-KEY": GATEWAY, "X-Grant-Scope-Restrict": f"cloud-session:{agent}"}
    if mandant:
        kopf["X-Caller-Tenant"] = mandant
    return e["c"].post("/storage/upload", headers=kopf, data={k: v for k, v in data.items() if v is not None})


def _anzahl(e):
    s = e["S"]()
    try:
        return s.query(StorageObject).count()
    finally:
        s.close()


def _abgelehnt(e, r):
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "privat_konto_unverschluesselt"
    assert _anzahl(e) == 0 and e["queued"] == []


def test_private_agent_registers_a_video_of_the_area(medien):
    r = _einbinden(medien)
    assert r.status_code == 200, r.text
    o = _obj(medien, r.json()["id"])
    assert o.storage_mode == "reference" and o.reference_path == str(medien["film"])
    assert not o.is_public and not o.encrypted and o.metadata_json["private_media"] is True
    assert o.origin_tenant == TENANT
    assert medien["queued"] == [((o.id,), {"source_path": str(medien["film"].resolve())})]
    assert not list(medien["up"].rglob("film*")), "no copy of the original"
    # stays private: nobody without a signature gets the bytes
    assert medien["c"].get(f"/storage/media/{o.id}").status_code == 403


@pytest.mark.parametrize("felder", [
    {"zweck": None},                        # an ordinary area: the state of every area before N4
    {"zweck": "firmenablage"},
    {"zweck": None, "art": "webseite"},     # public area, not the choice of the customer start
    {"mandant": "anderer-kunde"},
    {"sicht": "/srv/opencloud-views/andere"},
    {"modus": 0o664},                       # writable by others: not trustworthy
])
def test_other_areas_stay_refused(medien, felder):
    _binden(medien, **felder)
    _abgelehnt(medien, _einbinden(medien))


def test_assignment_of_another_owner_stays_refused(medien, monkeypatch):
    from storage import referenz_wurzeln as W
    monkeypatch.setattr(W, "_VERTRAUTE_UIDS", frozenset({os.getuid() + 1}))
    _abgelehnt(medien, _einbinden(medien))


def test_area_without_assignment_or_mount_stays_refused(medien):
    medien["mounts"].clear()
    _abgelehnt(medien, _einbinden(medien))
    medien["mounts"].add(medien["view"])
    (medien["owners"] / f"{medien['view'].name}.json").unlink()
    _abgelehnt(medien, _einbinden(medien))


@pytest.mark.parametrize("eingehaengt", ["anderer-space", None])
def test_another_space_mounted_on_the_view_stays_refused(medien, eingehaengt):
    medien["space"][medien["view"]] = eingehaengt
    _abgelehnt(medien, _einbinden(medien))


@pytest.mark.parametrize("flag", [0, OSError("transport endpoint is not connected")])
def test_a_writable_or_unreadable_mount_stays_refused(medien, flag):
    medien["flags"][medien["view"]] = flag
    _abgelehnt(medien, _einbinden(medien))


@pytest.mark.parametrize("space_id", [None, "", "b", "a$"])
def test_assignment_without_a_space_stays_refused(medien, space_id):
    medien["space"][medien["view"]] = None if space_id != "b" else "b"
    _binden(medien, space_id=space_id)
    _abgelehnt(medien, _einbinden(medien))


@pytest.mark.parametrize("extra", [
    {"private": None}, {"is_public": "true"}, {"visibility_level": "intern"},
    {"ai_mode": "safety"}, {"ai_mode": "vision"}, {"analyze": "true"},
    {"ai_tasks": "vision"}, {"transcribe_audio": "true"},
    {"owner_email": "offen@example.org"}, {"external_uri": "https://example.org/x.mp4"},
    {"hls_result": "true", "reference_id": "1"}, {"storage_mode": "external"}, {"storage_mode": "copy"},
])
def test_only_the_plain_private_registration_passes(medien, extra):
    _abgelehnt(medien, _einbinden(medien, **extra))


def test_no_other_files_and_no_way_out_of_the_area(medien):
    foto = medien["view"] / "foto.jpg"
    foto.write_bytes(b"\xff\xd8\xff")
    draussen = medien["tmp"] / "tagebuch.mp4"
    draussen.write_bytes(b"geheim")
    link = medien["view"] / "link.mp4"
    link.symlink_to(draussen)
    for pfad in (foto, draussen, link, medien["view"] / "fehlt.mp4", medien["view"],
                 f"{medien['view']}/../../tagebuch.mp4", "film.mp4"):
        _abgelehnt(medien, _einbinden(medien, pfad=pfad))


def test_the_verified_tenant_decides(medien):
    _abgelehnt(medien, _einbinden(medien, mandant="anderer-kunde"))
    _abgelehnt(medien, _einbinden(medien, mandant=None))


def test_the_area_still_needs_its_reference_root(medien, monkeypatch):
    monkeypatch.setenv("STORAGE_REFERENCE_TENANT_ROOTS", "")
    r = _einbinden(medien)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "reference_forbidden", r.text
    assert _anzahl(medien) == 0


def test_bytes_of_a_private_account_are_still_encrypted_or_refused(medien):
    """The exception opens no way for uploaded bytes, also not with the path of an allowed video."""
    kopf = {"X-API-KEY": GATEWAY, "X-Grant-Scope-Restrict": f"cloud-session:{AGENT}", "X-Caller-Tenant": TENANT}
    r = medien["c"].post("/storage/upload", headers=kopf, files={"file": ("film.mp4", b"geheim", "video/mp4")},
                         data={"storage_mode": "reference", "reference_path": str(medien["film"]),
                               "private": "true", "ai_mode": "none", "grant_scope": f"cloud-session:{AGENT}"})
    _abgelehnt(medien, r)


def test_open_account_needs_no_marked_area(medien):
    _binden(medien, zweck=None)
    r = _einbinden(medien, agent="OffenerAgent")
    assert r.status_code == 200, r.text


# --- #6799 M2: the proof holds at every later use of the source, not only at registration ---

def _stoeren(e, wie):
    sicht = e["view"]
    if wie == "anderer_space":
        e["space"][sicht] = "fremd"
    elif wie == "ohne_space_kennung":
        e["space"][sicht] = None
    elif wie == "schreibbar":
        e["flags"][sicht] = 0
    elif wie == "nicht_eingehaengt":
        e["mounts"].clear()
    elif wie == "anderer_mandant":
        _binden(e, mandant="anderer-kunde")
    elif wie == "neuer_space_zugeordnet":
        _binden(e, space_id="a$neu")
        e["space"][sicht] = "neu"
    elif wie == "ohne_zuordnung":
        (e["owners"] / f"{sicht.name}.json").unlink()


STOERUNGEN = ["anderer_space", "ohne_space_kennung", "schreibbar", "nicht_eingehaengt", "anderer_mandant",
              "neuer_space_zugeordnet", "ohne_zuordnung"]


def _lesen(e, oid, **params):
    from test_referenz_hls_7281_i7 import MASTER
    return e["c"].get(f"/storage/media/{oid}", headers={"X-API-KEY": MASTER}, params=params)


@pytest.fixture(params=["ohne_datei_id", "mit_datei_id"])
def eingebunden(medien, request, monkeypatch):
    """Registered through the real route; only that route records the space."""
    from storage import opencloud
    if request.param == "mit_datei_id":
        monkeypatch.setattr(opencloud, "file_id", lambda p: "id-1" if Path(p) == medien["film"] else None)
    oid = _einbinden(medien).json()["id"]
    o = _obj(medien, oid)
    assert o.opencloud_space_id == "b"
    assert o.opencloud_file_id == ("id-1" if request.param == "mit_datei_id" else None)
    assert _lesen(medien, oid).status_code == 200
    medien["oid"] = oid
    return medien


@pytest.mark.parametrize("wie", STOERUNGEN)
def test_registered_video_is_not_read_from_another_mount(eingebunden, wie):
    from storage import references
    e, oid = eingebunden, eingebunden["oid"]
    _stoeren(e, wie)
    r = _lesen(e, oid)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "reference_root_unavailable", r.text
    assert _lesen(e, oid, width=32, format="jpg").status_code == 503      # nothing derived from it either
    o = _obj(e, oid)
    assert references.path_at_read(o) is None                             # source of transcoding and checks
    assert o.reference_state == "ok", "a wrong mount is no deleted file"


def test_reading_goes_on_when_the_right_mount_is_back(eingebunden):
    e, oid = eingebunden, eingebunden["oid"]
    e["flags"][e["view"]] = 0
    assert _lesen(e, oid).status_code == 503
    e["flags"][e["view"]] = os.ST_RDONLY
    assert _lesen(e, oid).status_code == 200


@pytest.mark.parametrize("wie,gesperrt", [
    (("nicht_eingehaengt",), False), (("anderer_space",), True), (("schreibbar",), True), (("anderer_mandant",), True),
    (("neuer_space_zugeordnet",), True), (("ohne_zuordnung",), True),
    (("neuer_space_zugeordnet", "nicht_eingehaengt"), True), (("anderer_mandant", "nicht_eingehaengt"), True),
    (("ohne_zuordnung", "nicht_eingehaengt"), True),
])
def test_stream_goes_on_only_while_the_view_is_merely_unmounted(eingebunden, wie, gesperrt):
    from storage import references
    for w in wie:
        _stoeren(eingebunden, w)
    assert references.source_for_stream(_obj(eingebunden, eingebunden["oid"])).blocked is gesperrt


def test_views_without_assignments_read_as_before(eingebunden, monkeypatch):
    """A customer instance without STORAGE_REFERENCE_VIEW_OWNERS_DIR."""
    monkeypatch.delenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR")
    eingebunden["flags"][eingebunden["view"]] = 0
    assert _lesen(eingebunden, eingebunden["oid"]).status_code == 200


def test_reference_without_recorded_space_is_never_adopted(eingebunden):
    """Registered before the proof existed: today's assignment says nothing about its origin."""
    e, oid = eingebunden, eingebunden["oid"]
    s = e["S"]()
    s.get(StorageObject, oid).opencloud_space_id = None
    s.commit()
    s.close()
    for _ in range(2):
        assert _lesen(e, oid).status_code == 503
        assert _obj(e, oid).opencloud_space_id is None


@pytest.mark.parametrize("wie", STOERUNGEN[:5] + ["ohne_zuordnung"])
def test_open_account_cannot_register_from_an_unproven_view(medien, wie):
    _binden(medien, zweck=None)
    _stoeren(medien, wie)
    r = _einbinden(medien, agent="OffenerAgent")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "reference_root_unavailable", r.text
    assert _anzahl(medien) == 0
