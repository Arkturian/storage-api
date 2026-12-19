"""#6443 part 1 (with #6320): a reference follows its Drive file by OpenCloud id.

Until now an agent-registered reference under a Drive view was bound to the
path: rename the file in the Drive and the link answered 410, the stream 403.
Now the object keeps `user.oc.id` and finds its file again inside that view.

Through main.app, like the customer's calls; the views are plain folders with
the same extended attributes OpenCloud writes.
"""
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_referenz_hls_7281_i7 import KUNDE, _obj, _register, _set, _video, _zugang, env  # noqa: E402,F401

from storage import references  # noqa: E402

try:  # absent on the commit before: the cases must fail on behaviour, not on import
    from storage import drive_kennung
except ImportError:
    drive_kennung = None

OCID = "user.oc.id"


def _mit_id(path: Path, kennung=None) -> str:
    kennung = kennung or str(uuid.uuid4())
    os.setxattr(str(path), OCID, kennung.encode())
    return kennung


class Uhr:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def drive(env, tmp_path):  # noqa: F811
    if not hasattr(os, "setxattr"):
        pytest.skip("Python has no xattrs on this platform (#7418)")
    try:
        os.setxattr(str(env["view"] / "keep.txt"), "user.test", b"1")
    except OSError:
        pytest.skip("filesystem without user xattrs")
    env["mp"].setenv("OPENCLOUD_VIEWS_ROOT", str(env["views"]))
    uhr = Uhr()
    if drive_kennung is not None:
        env["mp"].setattr(drive_kennung, "suche", drive_kennung.KennungSuche(clock=uhr))
    env["uhr"] = uhr
    return env


def _bild(e, name="logo.txt", text="hallo"):
    p = e["view"] / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    kennung = _mit_id(p)
    r = _register(e, p)
    assert r.status_code == 200, r.text
    return r.json()["id"], p, kennung


def _media(e, oid):
    return e["c"].get(f"/storage/media/{oid}", headers={"X-API-KEY": KUNDE})


def test_renamed_file_keeps_its_link(drive):
    """Old: 410 reference_missing."""
    oid, p, kennung = _bild(drive)
    p.rename(p.with_name("neues-logo.txt"))
    r = _media(drive, oid)
    assert r.status_code == 200, r.text
    assert r.text == "hallo"
    o = _obj(drive, oid)
    assert o.reference_path == str(p.with_name("neues-logo.txt"))
    assert o.opencloud_file_id == kennung and o.original_filename == "neues-logo.txt"


def test_moved_file_keeps_its_link(drive):
    oid, p, _ = _bild(drive)
    ziel = drive["view"] / "a" / "b" / "logo.txt"
    ziel.parent.mkdir(parents=True)
    p.rename(ziel)
    assert _media(drive, oid).text == "hallo"
    # and again, after the path table has run out
    drive["uhr"].t += 1000
    ziel2 = drive["view"] / "c.txt"
    ziel.rename(ziel2)
    assert _media(drive, oid).text == "hallo"
    assert _obj(drive, oid).reference_path == str(ziel2)


def test_chosen_name_survives_a_rename(drive):
    p = drive["view"] / "x.txt"
    p.write_text("hallo")
    _mit_id(p)
    oid = _register(drive, p, original_filename="Unser Logo.txt").json()["id"]
    p.rename(p.with_name("y.txt"))
    assert _media(drive, oid).status_code == 200
    assert _obj(drive, oid).original_filename == "Unser Logo.txt"


def test_stream_follows_a_renamed_video(drive):
    """Old: 403 gesperrt. The HLS stays valid, nothing is transcoded again."""
    vid = drive["view"] / "film.mp4"
    _video(vid)
    _mit_id(vid)
    oid = _register(drive, vid).json()["id"]
    drive["queued"].clear()
    neu = drive["view"] / "Videos" / "intro.mp4"
    neu.parent.mkdir()
    vid.rename(neu)
    assert _zugang(drive, _obj(drive, oid)).status_code == 200
    assert _obj(drive, oid).reference_path == str(neu), "new path stored after the response"
    assert drive["queued"] == []


def test_deleted_file_answers_410_and_blocks_the_stream(drive):
    vid = drive["view"] / "film.mp4"
    _video(vid)
    _mit_id(vid)
    oid = _register(drive, vid).json()["id"]
    trash = drive["view"] / ".Trash"
    trash.mkdir()
    vid.rename(trash / "film.mp4")  # OpenCloud's bin: same id, hidden folder
    r = _media(drive, oid)
    assert r.status_code == 410 and r.json()["detail"]["code"] == "reference_missing"
    assert _zugang(drive, _obj(drive, oid)).status_code == 403
    drive["uhr"].t += 1000
    (trash / "film.mp4").rename(drive["view"] / "zurueck.mp4")  # restored elsewhere
    assert _media(drive, oid).status_code == 200


def test_other_file_under_the_old_name_is_not_served(drive):
    """Old: the link to document A showed document B."""
    oid, p, _ = _bild(drive, "vertrag.txt", "Dokument A")
    p.unlink()
    p.write_text("Dokument B")
    _mit_id(p)
    r = _media(drive, oid)
    assert r.status_code == 410 and "Dokument B" not in r.text


def test_name_taken_over_after_a_rename(drive):
    oid, p, _ = _bild(drive, "logo.txt", "alt")
    p.rename(p.with_name("logo-alt.txt"))
    p.write_text("neu")
    _mit_id(p)
    assert _media(drive, oid).text == "alt"


def test_file_moved_into_another_view_is_not_followed(drive):
    oid, p, _ = _bild(drive)
    andere = drive["views"] / "anderer-kunde"
    andere.mkdir()
    p.rename(andere / "logo.txt")
    assert _media(drive, oid).status_code == 410


def test_unmounted_view_is_not_a_deletion(drive):
    oid, p, _ = _bild(drive)
    for q in drive["view"].iterdir():
        q.unlink()
    r = _media(drive, oid)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "reference_root_unavailable"
    drive["view"].rmdir()
    drive["uhr"].t += 1000
    assert _media(drive, oid).status_code == 503


def test_unreadable_folder_is_not_a_deletion(drive):
    oid, p, _ = _bild(drive)
    zu = drive["view"] / "zu"
    zu.mkdir()
    p.rename(zu / "logo.txt")
    zu.chmod(0)
    try:
        if os.access(zu, os.R_OK):
            pytest.skip("root reads everything")
        r = _media(drive, oid)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "reference_unreadable"
    finally:
        zu.chmod(0o755)


def test_reference_from_before_gets_its_id_on_the_next_read(drive):
    oid, p, kennung = _bild(drive)
    _set(drive, oid, opencloud_file_id=None, opencloud_space_id=None)
    assert _media(drive, oid).status_code == 200
    assert _obj(drive, oid).opencloud_file_id == kennung
    p.rename(p.with_name("spaeter.txt"))
    assert _media(drive, oid).status_code == 200


def test_file_without_id_stays_bound_to_its_path(drive):
    p = drive["view"] / "ohne.txt"
    p.write_text("hallo")
    oid = _register(drive, p).json()["id"]
    assert _obj(drive, oid).opencloud_file_id is None
    p.rename(p.with_name("weg.txt"))
    assert _media(drive, oid).status_code == 410


def test_dead_links_share_one_walk(drive):
    """A dead public link must not read the whole view on every request."""
    from storage import opencloud
    tote = [_bild(drive, f"t{i}.txt", f"t{i}") for i in range(3)]
    laeufe = []
    echt = opencloud.iter_files
    drive["mp"].setattr(opencloud, "iter_files", lambda root, errors=None: laeufe.append(root) or echt(root, errors))
    for _, p, _k in tote:
        p.unlink()
    for _ in range(5):
        for oid, _, _k in tote:
            assert _media(drive, oid).status_code == 410
    assert len(laeufe) == 1
    drive["uhr"].t += 16
    assert _media(drive, tote[0][0]).status_code == 410
    assert len(laeufe) == 2


def test_check_run_marks_missing_only_after_a_second_walk(drive):
    """The file moves during the first walk, from a folder not yet read into one already read."""
    import io

    from scripts import reference_check
    oid, p, _ = _bild(drive, "z/logo.txt")
    tot, q, _k = _bild(drive, "tot.txt")
    q.unlink()
    ziel = drive["view"] / "a" / "logo.txt"
    ziel.parent.mkdir()
    p.rename(drive["tmp"] / "unterwegs")
    from storage import opencloud
    echt, laeufe = opencloud.iter_files, []

    def lauf(root, errors=None):
        laeufe.append(root)
        yield from list(echt(root, errors))
        if len(laeufe) == 1:
            (drive["tmp"] / "unterwegs").rename(ziel)

    drive["mp"].setattr(opencloud, "iter_files", lauf)
    s = drive["S"]()
    try:
        summary = reference_check.run(s, out=io.StringIO())
    finally:
        s.close()
    assert summary["missing"] == 1 and summary["moved"] == 1, summary
    assert _obj(drive, oid).reference_state == references.STATE_OK
    assert _obj(drive, tot).reference_state == "missing"
