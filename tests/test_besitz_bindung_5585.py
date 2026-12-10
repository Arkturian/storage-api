"""#5585: a person deletes the files of her own agents.

Gateway uploads belong to system@api and are bound to the agent's scope, so
before this no human could delete them. Now a person bound as holder
(cloud-user:<id>, granted_via upload or nachtrag-5585) may delete; a share
does not count, a foreign person does not. The backfill script binds only
files from the time the current owner holds the agent (Cloud, 10.12.).
Real REST path (portal-dienst key with X-On-Behalf-Of) and the script itself.
"""
import io
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import MediaGrant, StorageObject, User  # noqa: E402
from scripts import nachtrag_besitzer_5585 as nachtrag  # noqa: E402
from tests.test_portal_dienst_4821 import OBO, PERSON, PORTAL, _ensure, env  # noqa: E402,F401

OTHER = "andere-5585@example.org"


def _system_id(S):
    s = S()
    try:
        return s.query(User.id).filter(User.email == "system@api").first()[0]
    finally:
        s.close()


def _obj(S, name, grants, created=None):
    s = S()
    try:
        sid = s.query(User.id).filter(User.email == "system@api").first()[0]
        o = StorageObject(object_key=f"k/{name}", original_filename=f"{name}.png", file_url=f"/u/{name}.png",
                          mime_type="image/png", file_size_bytes=10, checksum=f"c-{name}", is_public=False,
                          owner_user_id=sid, tenant_id="arkturian", context="t",
                          metadata_json={"private_media": True},
                          created_at=created or datetime(2026, 12, 10, 9, 0))
        s.add(o)
        s.flush()
        for scope, via in grants:
            s.add(MediaGrant(object_id=o.id, scope=scope, granted_by_user_id=sid, granted_via=via))
        s.commit()
        return o.id
    finally:
        s.close()


def _exists(S, oid):
    s = S()
    try:
        return s.query(StorageObject).filter(StorageObject.id == oid).first() is not None
    finally:
        s.close()


# ── Deleting over the portal path ────────────────────────────────────────────

def test_person_deletes_a_file_bound_to_her_by_the_backfill(env):
    c, S = env
    pid = _ensure(c)
    oid = _obj(S, "agentfile", [("cloud-session:MeinAgent", "upload"), (f"cloud-user:{pid}", "nachtrag-5585")])
    r = c.delete(f"/storage/{oid}", headers=OBO)
    assert r.status_code == 200, r.text
    assert not _exists(S, oid)


def test_person_deletes_a_file_bound_at_upload(env):
    c, S = env
    pid = _ensure(c)
    oid = _obj(S, "chatgpt", [(f"cloud-user:{pid}", "upload")])
    assert c.delete(f"/storage/{oid}", headers=OBO).status_code == 200
    assert not _exists(S, oid)


def test_foreign_person_cannot_delete(env):
    c, S = env
    _ensure(c)
    s = S()
    s.add(User(email=OTHER, display_name="o", password_hash="", api_key=None, trust_level="user", device_ids=[]))
    s.commit()
    other = s.query(User.id).filter(User.email == OTHER).first()[0]
    s.close()
    oid = _obj(S, "foreign", [(f"cloud-user:{other}", "nachtrag-5585")])
    assert c.delete(f"/storage/{oid}", headers=OBO).status_code == 404
    assert _exists(S, oid)


def test_a_share_alone_does_not_allow_deleting(env):
    c, S = env
    pid = _ensure(c)
    oid = _obj(S, "shared", [("cloud-session:Fremd", "upload"), (f"cloud-user:{pid}", "share-ro:cloud-session:Fremd")])
    assert c.delete(f"/storage/{oid}", headers=OBO).status_code == 404
    assert _exists(S, oid)


# ── The backfill ─────────────────────────────────────────────────────────────

ROWS = [
    {"agent": "mp-Buchhaltung", "owner_id": "u-marjan", "owner_email": "marjan-5585@example.org",
     "seit_utc": "2026-12-04T08:07:00Z", "grundlage": "besitzerwechsel"},
    {"agent": "AltAgent", "owner_id": "u-alex", "owner_email": "alex-5585@example.org",
     "seit_utc": "2026-11-13T08:10:00Z", "grundlage": "spaetestens_seit_beginn_protokoll"},
    {"agent": "Waise", "owner_id": "", "owner_email": "", "seit_utc": "", "grundlage": "ohne_owner_id"},
]


def _run(S, *argv, csv_rows=ROWS, tmp=None):
    path = tmp / "besitzer.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        import csv
        w = csv.DictWriter(f, fieldnames=list(ROWS[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    buf = io.StringIO()
    args = list(argv) if "--undo" in argv else ["--csv", str(path), *argv]
    assert nachtrag.main(args, session_factory=S, out=buf) == 0
    return json.loads(buf.getvalue())


def _grants(S, via="nachtrag-5585"):
    s = S()
    try:
        return {(g.object_id, g.scope) for g in s.query(MediaGrant).filter(MediaGrant.granted_via == via)}
    finally:
        s.close()


def _person_id(S, email):
    s = S()
    try:
        row = s.query(User.id).filter(User.email == email).first()
        return row[0] if row else None
    finally:
        s.close()


def test_backfill_binds_only_since_the_current_owner(env, tmp_path):
    c, S = env
    before = _obj(S, "mp-alt", [("cloud-session:mp-Buchhaltung", "upload")], datetime(2026, 12, 1, 10))
    after = _obj(S, "mp-neu", [("cloud-session:mp-Buchhaltung", "upload")], datetime(2026, 12, 5, 10))
    hexed = _obj(S, "mp-hex", [("cloud-session-x:" + "mp-Buchhaltung".encode().hex(), "upload")],
                 datetime(2026, 12, 6, 10))
    old_alt = _obj(S, "alt-vor", [("cloud-session:AltAgent", "upload")], datetime(2026, 11, 1, 10))
    new_alt = _obj(S, "alt-nach", [("cloud-session:AltAgent", "upload")], datetime(2026, 11, 20, 10))
    orphan = _obj(S, "waise", [("cloud-session:Waise", "upload")], datetime(2026, 12, 5, 10))

    dry = _run(S, tmp=tmp_path)
    assert dry["modus"] == "probelauf" and dry["hinzugefuegt"] == 0 and _grants(S) == set()
    assert dry["je_agent"]["mp-Buchhaltung"]["binden"] == 2
    assert dry["je_agent"]["mp-Buchhaltung"]["vor_seit_ausgelassen"] == 1
    assert dry["je_agent"]["AltAgent"] == {**dry["je_agent"]["AltAgent"], "binden": 1, "vor_seit_ausgelassen": 1}
    assert {"agent": "Waise", "grund": "ohne_owner_id"} in dry["ausgelassen"]
    assert "marjan-5585@example.org" not in json.dumps(dry)  # owners by id only

    res = _run(S, "--apply", tmp=tmp_path)
    assert res["hinzugefuegt"] == 3
    marjan, alex = _person_id(S, "marjan-5585@example.org"), _person_id(S, "alex-5585@example.org")
    assert _grants(S) == {(after, f"cloud-user:{marjan}"), (hexed, f"cloud-user:{marjan}"),
                          (new_alt, f"cloud-user:{alex}")}
    bound_objects = {oid for oid, _ in _grants(S)}
    assert before not in bound_objects and old_alt not in bound_objects and orphan not in bound_objects

    again = _run(S, "--apply", tmp=tmp_path)
    assert again["hinzugefuegt"] == 0  # idempotent

    gone = _run(S, "--undo", tmp=tmp_path)
    assert gone["entfernt"] == 3 and _grants(S) == set()
    assert len(_grants(S, via="upload")) == 6  # the upload bindings are untouched


def test_ensure_log_names_no_key_part_and_no_address(env, capsys):
    """#5905 follow-up: principals/ensure printed 6 characters of the key and the e-mail."""
    c, _S = env
    _ensure(c)
    out = capsys.readouterr().out
    assert "principal ensure: created id=" in out
    assert PORTAL[:6] not in out and PERSON not in out
