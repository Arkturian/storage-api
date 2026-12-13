"""#6443: web page files go out without the place and the device they came from.

Old: a photo that needed no rotation was served byte-exact, with GPS, serial
numbers and owner name; the object details named its coordinates to anyone.
"""
import io
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageCms

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_upstream_6448 import _mp4_mit_ort  # noqa: E402
from test_webseiten_6443 import _alle, _anonym, _bereich, _lauf, _mit_id, env, web  # noqa: E402,F401

SPUREN = (b"SN-4711", b"LENS-0815", b"Maria Muster", b"GPSLatitude", b"GEHEIM-ANHANG")


def _exif(orientierung=1) -> bytes:
    e = Image.Exif()
    e[0x0112] = orientierung
    e[0x013B] = "Maria Muster"
    e[0x010F] = "Kamera"
    ifd = e.get_ifd(0x8769)
    ifd[0xA430], ifd[0xA431], ifd[0xA435] = "Maria Muster", "SN-4711", "LENS-0815"
    gps = e.get_ifd(0x8825)
    gps[1], gps[2], gps[3], gps[4] = "N", (46.0, 37.0, 0.0), "E", (14.0, 18.0, 0.0)
    return e.tobytes()


ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
XMP = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><d exif:GPSLatitude="46,37N"/></x:xmpmeta>'


def _bild(fmt, orientierung=1, **kw) -> bytes:
    im = Image.effect_noise((64, 48), 60).convert("RGB")
    b = io.BytesIO()
    extra = {"xmp": XMP} if fmt in ("JPEG", "WEBP") else {}
    im.save(b, format=fmt, exif=_exif(orientierung), icc_profile=ICC, **extra, **kw)
    return b.getvalue()


def _veroeffentlicht(e, name, daten):
    sicht = _bereich(e, "kunde-web")
    p = sicht / name
    p.write_bytes(daten)
    _mit_id(p)
    out = _lauf(e)
    return out, p


@pytest.mark.parametrize("fmt,name,kw", [
    ("JPEG", "foto.jpg", {}), ("JPEG", "progressiv.jpg", {"progressive": True}),
    ("PNG", "foto.png", {}), ("WEBP", "foto.webp", {"lossless": True}), ("TIFF", "foto.tiff", {})])
def test_upright_photo_goes_out_without_place_and_device(web, fmt, name, kw):
    vorher = _bild(fmt, **kw)
    if fmt == "JPEG":
        vorher += b"GEHEIM-ANHANG"          # motion photos hang a video behind the picture
    assert b"SN-4711" in vorher
    out, p = _veroeffentlicht(web, name, vorher)
    assert out["bereiche"][0]["fehler"] == [], out
    r = _anonym(web, _alle(web)[0].id)
    assert r.status_code == 200
    for spur in SPUREN:
        assert spur not in r.content, spur
    a, b = Image.open(io.BytesIO(vorher)), Image.open(io.BytesIO(r.content))
    assert b.format == a.format and b.info.get("icc_profile") == ICC, "colour profile stays"
    assert not dict(b.getexif().get_ifd(0x8825)) and a.convert("RGB").tobytes() == b.convert("RGB").tobytes()
    assert p.read_bytes() == vorher, "the original in the Drive is untouched"
    h = web["c"].head(f"/storage/media/{_alle(web)[0].id}")
    assert h.headers.get("content-length") == str(len(r.content))


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_orientation_stays_readable(fmt):
    from storage import metadaten as M
    sauber = M._bild(_bild(fmt, orientierung=6))
    im = Image.open(io.BytesIO(sauber))
    assert dict(im.getexif()) == {0x0112: 6}
    assert b"SN-4711" not in sauber


def test_heic_is_written_again(web):
    pillow_heif = pytest.importorskip("pillow_heif")
    pillow_heif.register_heif_opener()
    b = io.BytesIO()
    Image.new("RGB", (64, 48), (9, 99, 199)).save(b, format="HEIF", exif=_exif())
    assert b"SN-4711" in b.getvalue()
    from storage import metadaten as M
    sauber = M._bild(b.getvalue())
    assert b"SN-4711" not in sauber and Image.open(io.BytesIO(sauber)).size == (64, 48)


def test_details_name_no_coordinates(web):
    _veroeffentlicht(web, "foto.jpg", _bild("JPEG"))
    o = _alle(web)[0]
    assert o.latitude is not None, "known to storage itself"
    d = web["c"].get(f"/storage/objects/{o.id}").json()
    assert d["latitude"] is None and d["longitude"] is None


def test_picture_without_metadata_is_served_as_it_is(web):
    b = io.BytesIO()
    Image.new("RGB", (32, 32), (1, 2, 3)).save(b, format="PNG")
    _veroeffentlicht(web, "logo.png", b.getvalue())
    o = _alle(web)[0]
    assert _anonym(web, o.id).content == b.getvalue()
    assert not [p for p in (web["up"] / "webview").rglob("*_rein_*") if p.suffix == ".png"], "no second file"


def test_video_goes_out_without_place(web, tmp_path):
    roh = tmp_path / "v.mp4"
    _mp4_mit_ort(roh)
    assert b"loci" in roh.read_bytes() and b"Privat" in roh.read_bytes()
    _veroeffentlicht(web, "film.mp4", roh.read_bytes() + struct.pack(">I", 24) + b"uuid" + b"GPSLatitude=46..")
    o = _alle(web)[0]
    r = _anonym(web, o.id)
    assert r.status_code == 200
    for spur in (b"loci", b"Privat", b"GPSLatitude"):
        assert spur not in r.content
    z = tmp_path / "z.mp4"
    z.write_bytes(r.content)
    n = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(z)],
                       capture_output=True, text=True).stdout.split()
    assert sorted(n) == ["audio", "video"]


def test_what_cannot_be_cleaned_is_not_published(web):
    out, _ = _veroeffentlicht(web, "kaputt.jpg", _bild("JPEG")[:900])
    o = _alle(web)
    assert out["bereiche"][0]["fehler"], "reported"
    assert all(not x.is_public for x in o)
    if o:
        assert _anonym(web, o[0].id).status_code == 403


def test_other_public_photos_stay_byte_exact(web):
    """Only web page areas: everything else is delivered as uploaded."""
    from test_referenz_hls_7281_i7 import KUNDE
    daten = _bild("JPEG")
    r = web["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE}, files={"file": ("a.jpg", daten, "image/jpeg")},
                      data={"is_public": "true", "ai_mode": "none", "reuse_existing": "false"})
    assert _anonym(web, r.json()["id"]).content == daten
