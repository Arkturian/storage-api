"""#6448 / Projekt 72 P2: photos from a trusted upstream, without the original.

A nachgebauter Freigabedienst (httpx.MockTransport) plays GoogleFoto's read
service on studio. No credentials of a real instance; the sync and the media
endpoint run through the real code and main.app.
"""
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_referenz_hls_7281_i7 import KUNDE, env  # noqa: E402,F401

from models import StorageObject  # noqa: E402

try:  # absent before #6448: the cases fail on behaviour, not on import
    from storage import upstreams as U
except ImportError:
    U = None

BASIS = "https://fotos-quelle.test"
SCHLUESSEL = "bearer-test-6448-nicht-echt"


def _jpeg_mit_gps(breite=3000, hoehe=2000) -> bytes:
    from PIL import Image
    im = Image.new("RGB", (breite, hoehe), (200, 30, 30))
    exif = Image.Exif()
    exif[0x010F] = "Kamera"                       # Make
    exif[0x0112] = 6                              # Orientation: rotate 90
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2], gps[3], gps[4] = "N", (46.0, 37.0, 0.0), "E", (14.0, 18.0, 0.0)
    out = io.BytesIO()
    im.save(out, format="JPEG", exif=exif.tobytes(),
            xmp=b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:Description exif:GPSLatitude="46"/></x:xmpmeta>')
    return out.getvalue()


def _mp4_mit_ort(path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=duration=1:size=320x240:rate=5", "-f", "lavfi", "-i", "sine=duration=1",
                    "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-metadata", "location=+46.6167+014.3000/", "-metadata", "title=Privat",
                    str(path)], check=True, timeout=60)


class Dienst:
    """The read service on studio, as the contract in #6448 describes it."""

    def __init__(self):
        self.album = {}          # id -> {"version", "typ", "name", "daten"}
        self.ausser_album = {}   # ids that exist but are not released
        self.aus = False
        self.liste_status = 200
        self.vollstaendig = True
        self.umleiten = False
        self.anfragen = []

    def bild(self, version="v1", daten=None, name="foto-a.jpg"):
        i = str(uuid.uuid4())
        self.album[i] = {"version": version, "typ": "bild", "name": name, "daten": daten or _jpeg_mit_gps()}
        return i

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.anfragen.append(request)
        if self.aus:
            raise httpx.ConnectError("studio sleeps", request=request)
        if request.headers.get("authorization") != f"Bearer {SCHLUESSEL}":
            return httpx.Response(401)
        if self.umleiten:
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/storage/tenants/keys"})
        teile = request.url.path.strip("/").split("/")
        if teile == ["v1", "freigaben"]:
            if self.liste_status != 200:
                return httpx.Response(self.liste_status)
            return httpx.Response(200, json={"vollstaendig": self.vollstaendig, "eintraege": [
                {"id": i, "version": e["version"], "typ": e["typ"], "name": e["name"]}
                for i, e in self.album.items()]})
        if len(teile) == 4 and teile[:2] == ["v1", "freigaben"]:
            e = self.album.get(teile[2])
            if e is None:
                return httpx.Response(404, json={"code": "nicht_freigegeben"})
            ctype = "image/jpeg" if e["typ"] == "bild" else "video/mp4"
            return httpx.Response(200, content=e["daten"], headers={"content-type": ctype, "etag": e["version"]})
        return httpx.Response(404)


@pytest.fixture
def quelle(env, tmp_path, monkeypatch):  # noqa: F811
    from storage.service import generic_storage
    monkeypatch.setattr(generic_storage, "thumbnails_dir", env["up"] / "thumbnails")
    monkeypatch.setattr(generic_storage, "webview_dir", env["up"] / "webview")
    monkeypatch.delenv("ABUSE_CHECK_ENABLED", raising=False)
    d = tmp_path / "upstreams.d"
    d.mkdir()
    key = d / "studio-fotos.bearer"
    key.write_text(SCHLUESSEL + "\n")
    key.chmod(0o600)
    conf = d / "studio-fotos.json"
    conf.write_text(json.dumps({"basis": BASIS, "schluessel": str(key), "mandant": "kunde67", "besitzer_id": 2}))
    conf.chmod(0o644)
    monkeypatch.setenv("STORAGE_UPSTREAMS_DIR", str(d))
    if U is not None:
        monkeypatch.setattr(U, "_VERTRAUTE_UIDS", frozenset({os.getuid()}))
    dienst = Dienst()
    env.update(dienst=dienst, conf=conf, key=key, updir=d)
    return env


def _abgleich(e):
    assert U is not None, "storage.upstreams does not exist"
    q = U.quellen()
    assert [x.name for x in q] == ["studio-fotos"]
    s = e["S"]()
    try:
        return asyncio.run(U.abgleichen(s, q[0], transport=httpx.MockTransport(e["dienst"])))
    finally:
        s.close()


def _obj(e, **flt):
    s = e["S"]()
    try:
        o = s.query(StorageObject).filter_by(**flt).one()
        s.expunge(o)
        return o
    finally:
        s.close()


def _media(e, oid, **params):
    return e["c"].get(f"/storage/media/{oid}", params=params)


# --- the source comes only from root-owned configuration ----------------------------

def test_upload_cannot_create_an_upstream_object(quelle):
    r = quelle["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE},
                         data={"storage_mode": "upstream", "external_uri": BASIS + "/v1/freigaben/x/bild"},
                         files={"file": ("a.jpg", b"x", "image/jpeg")})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "storage_mode_ungueltig", r.text


def test_free_url_to_our_hub_stays_blocked():
    """safe_fetch is unchanged: the hub's address is one of our own hosts."""
    from storage.safe_fetch import OutboundBlocked, check_url_resolvable
    with pytest.raises(OutboundBlocked):
        check_url_resolvable("https://192.46.232.130/v1/freigaben")
    assert "fotos-quelle" not in os.getenv("STORAGE_OUTBOUND_ALLOW_HOSTS", "")


def test_untrusted_config_or_key_is_ignored(quelle):
    assert U is not None
    quelle["conf"].chmod(0o666)
    assert U.quellen() == []
    quelle["conf"].chmod(0o644)
    quelle["key"].chmod(0o644)
    q = U.quellen()[0]
    with pytest.raises(U.UpstreamFehler):
        U.Client(q, transport=httpx.MockTransport(quelle["dienst"]))
    quelle["conf"].write_text(json.dumps({"basis": "http://fotos-quelle.test", "schluessel": str(quelle["key"]),
                                          "mandant": "kunde67", "besitzer_id": 2}))
    assert U.quellen() == []   # https only
    quelle["conf"].write_text(json.dumps({"basis": BASIS + "/umweg", "schluessel": str(quelle["key"]),
                                          "mandant": "kunde67", "besitzer_id": 2}))
    assert U.quellen() == []   # host only, no path


def test_redirect_is_refused_and_nothing_changes(quelle):
    quelle["dienst"].bild()
    quelle["dienst"].umleiten = True
    b = _abgleich(quelle)
    assert b.fehler and b.angelegt == []
    assert all(r.url.host == "fotos-quelle.test" for r in quelle["dienst"].anfragen)


# --- the album is the release ------------------------------------------------------------

def test_new_album_entry_becomes_a_public_web_version_without_gps(quelle):
    """Old: no such source; and the copy of an original kept GPS and full size."""
    from PIL import Image
    i = quelle["dienst"].bild()
    b = _abgleich(quelle)
    assert b.fehler == [] and len(b.angelegt) == 1, b.als_dict()
    o = _obj(quelle, upstream_asset_id=i)
    assert o.storage_mode == "upstream" and o.is_public and o.external_uri is None
    assert o.tenant_id == "kunde67" and o.collection_id == "upstream:studio-fotos"
    assert o.original_filename == "foto-a.jpg" and o.latitude is None
    r = _media(quelle, o.id)
    assert r.status_code == 200, r.text
    assert b"Exif" not in r.content and b"xmpmeta" not in r.content and b"Kamera" not in r.content
    im = Image.open(io.BytesIO(r.content))
    assert max(im.size) == 2560 and im.size == (1707, 2560), "upright, long edge capped"
    assert not im.getexif() and "xmp" not in im.info


def test_entry_outside_the_album_is_never_fetched(quelle):
    i = quelle["dienst"].bild()
    _abgleich(quelle)
    pfade = {r.url.path for r in quelle["dienst"].anfragen}
    assert pfade == {"/v1/freigaben", f"/v1/freigaben/{i}/bild"}


def test_removed_entry_answers_410_and_its_files_go(quelle):
    i = quelle["dienst"].bild()
    _abgleich(quelle)
    o = _obj(quelle, upstream_asset_id=i)
    datei = U.objekt_datei(o)
    assert datei.is_file()
    del quelle["dienst"].album[i]
    b = _abgleich(quelle)
    assert b.entzogen == [o.id]
    r = _media(quelle, o.id)
    assert r.status_code == 410 and r.json()["detail"]["code"] == "upstream_entzogen"
    assert not datei.exists()
    assert _obj(quelle, id=o.id).is_public is False
    # back in the album: same number, public again
    quelle["dienst"].album[i] = {"version": "v1", "typ": "bild", "name": "foto-a.jpg", "daten": _jpeg_mit_gps()}
    b = _abgleich(quelle)
    assert b.zurueck == [o.id] and _media(quelle, o.id).status_code == 200


def test_new_version_replaces_the_web_version(quelle):
    i = quelle["dienst"].bild(daten=_jpeg_mit_gps(800, 600))
    _abgleich(quelle)
    alt = _obj(quelle, upstream_asset_id=i)
    quelle["dienst"].album[i].update(version="v2", daten=_jpeg_mit_gps(1200, 900))
    b = _abgleich(quelle)
    neu = _obj(quelle, id=alt.id)
    assert b.erneuert == [alt.id] and neu.checksum != alt.checksum and neu.upstream_version == "v2"
    assert _abgleich(quelle).erneuert == [], "unchanged version is not fetched again"


def test_new_version_goes_through_the_abuse_check_again(quelle, monkeypatch):
    from storage import abuse_check
    i = quelle["dienst"].bild()
    _abgleich(quelle)
    o = _obj(quelle, upstream_asset_id=i)
    s = quelle["S"]()
    s.get(StorageObject, o.id).abuse_status = "clear"
    s.commit(); s.close()
    geprueft = []

    async def pruefen(db, obj, anlass):
        geprueft.append((obj.id, anlass))
        obj.abuse_status, obj.is_public, obj.public_pending = "hit", False, False
        db.commit()
        return "hit"

    monkeypatch.setenv("ABUSE_CHECK_ENABLED", "1")
    monkeypatch.setenv("ABUSE_CHECK_MODE", "scharf")
    monkeypatch.setattr(abuse_check, "check", pruefen)
    quelle["dienst"].album[i].update(version="v2", daten=_jpeg_mit_gps(900, 900))
    _abgleich(quelle)
    assert geprueft == [(o.id, "upstream")]
    assert _obj(quelle, id=o.id).is_public is False


def test_incomplete_or_failing_list_changes_nothing(quelle):
    i = quelle["dienst"].bild()
    _abgleich(quelle)
    o = _obj(quelle, upstream_asset_id=i)
    quelle["dienst"].album.clear()
    for stoerung in ("500", "teil"):
        if stoerung == "500":
            quelle["dienst"].liste_status = 500
        else:
            quelle["dienst"].liste_status, quelle["dienst"].vollstaendig = 200, False
        b = _abgleich(quelle)
        assert b.fehler and b.entzogen == []
        assert _media(quelle, o.id).status_code == 200


def test_studio_asleep_keeps_the_page_working(quelle):
    i = quelle["dienst"].bild()
    _abgleich(quelle)
    o = _obj(quelle, upstream_asset_id=i)
    quelle["dienst"].aus = True
    b = _abgleich(quelle)
    assert b.fehler and b.entzogen == []
    assert _media(quelle, o.id).status_code == 200
    assert _media(quelle, o.id, width=400, format="webp").status_code == 200


def test_missing_web_version_answers_503_not_404(quelle):
    i = quelle["dienst"].bild()
    _abgleich(quelle)
    o = _obj(quelle, upstream_asset_id=i)
    U.objekt_datei(o).unlink()
    r = _media(quelle, o.id)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "upstream_unavailable"
    assert r.headers.get("retry-after") == "300"


def test_bad_entry_is_skipped_good_ones_stay(quelle):
    gut = quelle["dienst"].bild()
    schlecht = quelle["dienst"].bild(daten=b"%PDF-1.4 kein bild")
    b = _abgleich(quelle)
    assert len(b.angelegt) == 1 and any(schlecht in f for f in b.fehler)
    assert _obj(quelle, upstream_asset_id=gut).is_public


def test_private_name_never_reaches_the_address(quelle):
    i = quelle["dienst"].bild(name="../Familie Urlaub/IMG 1234.HEIC")
    _abgleich(quelle)
    assert _obj(quelle, upstream_asset_id=i).original_filename == f"foto-{i[:8]}.jpg"


def test_video_is_remuxed_without_location_and_queued_for_hls(quelle, tmp_path):
    roh = tmp_path / "v.mp4"
    _mp4_mit_ort(roh)
    i = str(uuid.uuid4())
    quelle["dienst"].album[i] = {"version": "v1", "typ": "video", "name": "video-x.mp4", "daten": roh.read_bytes()}
    b = _abgleich(quelle)
    assert len(b.angelegt) == 1, b.als_dict()
    o = _obj(quelle, upstream_asset_id=i)
    tags = json.loads(subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                                      str(U.objekt_datei(o))], capture_output=True, check=True).stdout)
    assert not any("location" in k.lower() or k == "title" for k in tags["format"].get("tags", {}))
    assert quelle["queued"] == [((o.id,), {})]
    r = quelle["c"].get(
        f"/storage/media/{o.id}", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100


def test_withdrawn_video_blocks_its_stream(quelle, tmp_path):
    roh = tmp_path / "v.mp4"
    _mp4_mit_ort(roh)
    i = str(uuid.uuid4())
    quelle["dienst"].album[i] = {"version": "v1", "typ": "video", "name": "video-x.mp4", "daten": roh.read_bytes()}
    _abgleich(quelle)
    o = _obj(quelle, upstream_asset_id=i)
    uri = f"/uploads/storage/media/{o.tenant_id}/{o.object_key.rsplit('.', 1)[0]}_transcoded/720p_000.ts"
    assert quelle["c"].get("/storage/hls-zugang", headers={"X-Original-URI": uri}).status_code == 200
    quelle["dienst"].album.clear()
    _abgleich(quelle)
    assert quelle["c"].get("/storage/hls-zugang", headers={"X-Original-URI": uri}).status_code == 403


def test_video_is_queued_without_the_task_package(quelle, tmp_path, monkeypatch):
    """Same cause as in the web page areas (#6443, live 13.12.)."""
    roh = tmp_path / "v.mp4"
    _mp4_mit_ort(roh)
    quelle["dienst"].album[str(uuid.uuid4())] = {"version": "v1", "typ": "video", "name": "video-x.mp4",
                                                 "daten": roh.read_bytes()}
    monkeypatch.setitem(sys.modules, "tasks", None)
    monkeypatch.setitem(sys.modules, "tasks.transcoding", None)
    b = _abgleich(quelle)
    assert b.fehler == [] and len(quelle["queued"]) == 1
