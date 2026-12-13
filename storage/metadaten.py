"""Deliver web page files without the place and the device they came from (#6443).

A customer puts a photo into the web page area of his Drive and it is public a
few minutes later. The file itself says where it was taken, with which camera
(serial numbers) and whose camera it is. Decision of Cloud
(95b846c0, 13.12.2026): all of that goes at delivery, orientation and colour
profile stay, the original in the Drive is never touched.

* JPEG, PNG, WebP: rebuilt from their own segments/chunks without re-encoding.
  Only what is needed to show the picture is copied (allow list), plus a
  minimal EXIF with the orientation. Data behind the end of the picture
  (motion photos, previews) is dropped.
* HEIC, AVIF, TIFF: decoded and written again in the same format.
* Video: remuxed without re-encoding; tags, chapters and data streams (GPS
  tracks of action cameras) go.
* Nothing to remove: the original is served, no second file exists.

The clean file lies beside the other derivatives (``web_<stem>_rein_…``), so
opencloud.invalidate_derivatives drops it with them. Fail closed: what cannot
be cleaned is not published and not served (BereinigungFehler).

Not covered: audio tags, PDF and Office properties, SVG and GIF comments.
"""
from __future__ import annotations

import io
import json
import logging
import struct
import subprocess
from pathlib import Path
from typing import Optional

from storage import cache_files

logger = logging.getLogger(__name__)

_ORIENTIERUNG = 0x0112
_MAX_BILD = 200 * 1024 * 1024


class BereinigungFehler(Exception):
    """The file could not be cleaned; it must not be delivered."""


# --- minimal EXIF -------------------------------------------------------------------

def _exif(orientierung: int) -> bytes:
    """TIFF block with the orientation tag and nothing else."""
    return (b"MM\x00\x2a\x00\x00\x00\x08" + struct.pack(">H", 1)
            + struct.pack(">HHIHH", _ORIENTIERUNG, 3, 1, orientierung, 0) + b"\x00\x00\x00\x00")


def _orientierung(daten: bytes) -> int:
    from PIL import Image
    try:
        with Image.open(io.BytesIO(daten)) as im:
            o = im.getexif().get(_ORIENTIERUNG)
    except Exception as exc:
        raise BereinigungFehler(f"picture not readable ({type(exc).__name__})") from exc
    return o if isinstance(o, int) and 2 <= o <= 8 else 1


# --- JPEG ------------------------------------------------------------------------------

def _jpeg(d: bytes) -> bytes:
    out, exif_rein, i, n = [b"\xff\xd8"], False, 2, len(d)
    o = _orientierung(d)

    def exif_dazu():
        if o != 1:
            block = b"Exif\x00\x00" + _exif(o)
            out.append(b"\xff\xe1" + struct.pack(">H", len(block) + 2) + block)

    while True:
        if i + 2 > n or d[i] != 0xFF:
            raise BereinigungFehler("JPEG broken")
        m = d[i + 1]
        if m == 0xFF:          # fill byte
            i += 1
            continue
        if m == 0xD9:          # end of the picture: whatever follows is not shown
            out.append(b"\xff\xd9")
            return b"".join(out)
        if m == 0x01 or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if i + 4 > n:
            raise BereinigungFehler("JPEG broken")
        ende = i + 2 + struct.unpack(">H", d[i + 2:i + 4])[0]
        if ende > n:
            raise BereinigungFehler("JPEG broken")
        inhalt = d[i + 4:ende]
        ist_jfif = m == 0xE0 and inhalt.startswith(b"JFIF\x00")
        if not exif_rein and not ist_jfif:
            exif_dazu()
            exif_rein = True
        if 0xE0 <= m <= 0xEF or m == 0xFE:
            if (ist_jfif or (m == 0xE2 and inhalt.startswith(b"ICC_PROFILE\x00"))
                    or (m == 0xEE and inhalt.startswith(b"Adobe"))):
                # a JFIF header may carry a thumbnail: keep the fixed part only
                stueck = inhalt[:12] + b"\x00\x00" if ist_jfif else inhalt
                out.append(bytes([0xFF, m]) + struct.pack(">H", len(stueck) + 2) + stueck)
        else:
            out.append(d[i:ende])
        i = ende
        if m == 0xDA:          # picture data up to the next real marker
            j = i
            while True:
                j = d.find(b"\xff", j)
                if j < 0 or j + 1 >= n:
                    raise BereinigungFehler("JPEG ends inside the picture")
                if d[j + 1] == 0x00 or 0xD0 <= d[j + 1] <= 0xD7:
                    j += 2
                    continue
                break
            out.append(d[i:j])
            i = j


# --- PNG -------------------------------------------------------------------------------

_PNG_KOPF = b"\x89PNG\r\n\x1a\n"
_PNG_BLEIBT = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"sBIT",
               b"bKGD", b"hIST", b"pHYs", b"cICP", b"mDCV", b"cLLI", b"acTL", b"fcTL", b"fdAT"}


def _png(d: bytes) -> bytes:
    import zlib
    out, i = [_PNG_KOPF], 8
    o = _orientierung(d)
    while True:
        if i + 12 > len(d):
            raise BereinigungFehler("PNG broken")
        laenge, typ = struct.unpack(">I", d[i:i + 4])[0], d[i + 4:i + 8]
        ende = i + 12 + laenge
        if ende > len(d):
            raise BereinigungFehler("PNG broken")
        if typ in _PNG_BLEIBT:
            out.append(d[i:ende])
        if typ == b"IHDR" and o != 1:
            e = _exif(o)
            out.append(struct.pack(">I", len(e)) + b"eXIf" + e + struct.pack(">I", zlib.crc32(b"eXIf" + e)))
        if typ == b"IEND":
            return b"".join(out)
        i = ende


# --- WebP ------------------------------------------------------------------------------

_WEBP_BLEIBT = {b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"}


def _webp(d: bytes) -> bytes:
    teile, i = [], 12
    o = _orientierung(d)
    ende_datei = min(len(d), 8 + struct.unpack("<I", d[4:8])[0])
    while i + 8 <= ende_datei:
        typ, laenge = d[i:i + 4], struct.unpack("<I", d[i + 4:i + 8])[0]
        ende = i + 8 + laenge
        if ende > ende_datei:
            raise BereinigungFehler("WebP broken")
        if typ in _WEBP_BLEIBT:
            inhalt = d[i + 8:ende]
            if typ == b"VP8X":   # flags: EXIF 0x08, XMP 0x04
                inhalt = bytes([(inhalt[0] & ~0x0C) | (0x08 if o != 1 else 0)]) + inhalt[1:]
            teile.append(typ + struct.pack("<I", laenge) + inhalt + (b"\x00" if laenge % 2 else b""))
        i = ende + laenge % 2
    if not teile:
        raise BereinigungFehler("WebP broken")
    if o != 1 and teile[0].startswith(b"VP8X"):
        e = _exif(o)
        teile.append(b"EXIF" + struct.pack("<I", len(e)) + e + (b"\x00" if len(e) % 2 else b""))
    k = b"WEBP" + b"".join(teile)
    return b"RIFF" + struct.pack("<I", len(k)) + k


# --- formats we decode and write again ------------------------------------------------

def _neu_geschrieben(d: bytes) -> bytes:
    from PIL import Image, ImageOps

    from storage.pillow_plugins import ensure_heif_support
    ensure_heif_support()
    try:
        with Image.open(io.BytesIO(d)) as im:
            fmt, icc = im.format, im.info.get("icc_profile")
            bild = ImageOps.exif_transpose(im)
            sauber = Image.frombytes(bild.mode, bild.size, bild.tobytes())
        out = io.BytesIO()
        extra = {"icc_profile": icc} if icc else {}
        if fmt == "TIFF":
            sauber.save(out, format="TIFF", compression="tiff_lzw", **extra)
        else:
            sauber.save(out, format=fmt, quality=90, **extra)
        return out.getvalue()
    except Exception as exc:
        raise BereinigungFehler(f"picture not writable without its metadata ({type(exc).__name__})") from exc


def _bild(d: bytes) -> Optional[bytes]:
    """The clean picture, the same bytes if there was nothing to remove, or
    None for a format this module does not treat."""
    if d.startswith(b"\xff\xd8\xff"):
        return _geprueft(d, _jpeg(d))
    if d.startswith(_PNG_KOPF):
        return _geprueft(d, _png(d))
    if d[:4] == b"RIFF" and d[8:12] == b"WEBP":
        return _geprueft(d, _webp(d))
    if d[:4] in (b"II*\x00", b"MM\x00*") or (d[4:8] == b"ftyp" and d[8:12] in (
            b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis")):
        return _neu_geschrieben(d)
    return None


def _geprueft(vorher: bytes, nachher: bytes) -> bytes:
    """Never hand out a picture our own rebuild damaged."""
    if nachher == vorher:
        return vorher
    from PIL import Image
    try:
        with Image.open(io.BytesIO(vorher)) as a, Image.open(io.BytesIO(nachher)) as b:
            b.load()
            gleich = a.size == b.size and a.mode == b.mode and set(b.getexif()) <= {_ORIENTIERUNG}
    except Exception as exc:
        raise BereinigungFehler(f"clean picture not readable ({type(exc).__name__})") from exc
    if not gleich:
        raise BereinigungFehler("clean picture differs from the original")
    return nachher


# --- video ------------------------------------------------------------------------------

_HARMLOS = {"major_brand", "minor_version", "compatible_brands", "language", "handler_name", "vendor_id", "encoder",
            "bps", "duration", "number_of_frames", "number_of_bytes", "alpha_mode"}
_MP4_BOXEN = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"moof", b"mfra", b"sidx", b"styp"}
_BEHAELTER = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".webm": "webm", ".mkv": "matroska"}


def _fremde_boxen(path: Path) -> bool:
    """Top-level MP4/MOV boxes that only carry metadata (XMP lives in `uuid`)."""
    with open(path, "rb") as f:
        groesse = path.stat().st_size
        pos = 0
        while pos + 8 <= groesse:
            f.seek(pos)
            kopf = f.read(16)
            laenge, typ = struct.unpack(">I", kopf[:4])[0], kopf[4:8]
            if typ not in _MP4_BOXEN:
                return True
            if laenge == 1:
                laenge = struct.unpack(">Q", kopf[8:16])[0]
            if laenge == 0:
                return False
            if laenge < 8:
                return True
            pos += laenge
    return False


def _video_angaben(path: Path) -> bool:
    """Does the video carry anything but sound and picture?"""
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
                        "-show_chapters", str(path)], capture_output=True, timeout=120)
    if r.returncode != 0:
        raise BereinigungFehler("video not readable")
    info = json.loads(r.stdout or b"{}")
    tags = set(info.get("format", {}).get("tags", {}) or {})
    for s in info.get("streams", []):
        if s.get("codec_type") not in ("video", "audio", "subtitle") or (s.get("disposition") or {}).get("attached_pic"):
            return True
        tags |= set(s.get("tags", {}) or {})
    if info.get("chapters") or {t.lower() for t in tags} - _HARMLOS:
        return True
    return path.suffix.lower() in (".mp4", ".m4v", ".mov") and _fremde_boxen(path)


def _video(src: Path, suffix: str, ziel: Path) -> None:
    fmt = _BEHAELTER.get(suffix)
    if fmt is None:
        raise BereinigungFehler(f"video format {suffix or '?'} cannot be cleaned")
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:V", "-map", "0:a?", "-c", "copy",
           "-map_metadata", "-1", "-map_metadata:s:v", "-1", "-map_metadata:s:a", "-1", "-map_chapters", "-1", "-dn"]
    if fmt in ("mp4", "mov"):
        cmd += ["-movflags", "+faststart"]
    r = subprocess.run(cmd + ["-f", fmt, str(ziel)], capture_output=True, timeout=1800)
    if r.returncode != 0:
        raise BereinigungFehler("video remux failed")


# --- delivery ----------------------------------------------------------------------------

def _ablage(obj, suffix: str) -> Path:
    from storage.service import generic_storage
    stamm = Path(obj.object_key).stem
    return generic_storage.webview_dir / (obj.tenant_id or "_") / f"web_{stamm}_rein_{(obj.checksum or 'x')[:12]}{suffix}"


def _behandelt(obj) -> str:
    art = (obj.mime_type or "").split("/")[0].lower()
    return art if art in ("image", "video") else ""


def fertige_datei(obj, src: Path) -> Optional[Path]:
    """What is served for this file if that is already known; never builds."""
    if not _behandelt(obj) or cache_files.ready(_ablage(obj, ".original")):
        return src
    sauber = _ablage(obj, src.suffix.lower())
    return sauber if cache_files.ready(sauber) else None


def saubere_datei(obj, src: Path) -> Path:
    """The file to deliver for a web page object: `src` itself if it carries
    nothing to remove, else its clean version. Raises BereinigungFehler."""
    fertig = fertige_datei(obj, src)
    if fertig is not None:
        return fertig
    ziel = _ablage(obj, src.suffix.lower())
    if _behandelt(obj) == "image":
        if src.stat().st_size > _MAX_BILD:
            raise BereinigungFehler("picture too large to clean")
        vorher = src.read_bytes()
        nachher = _bild(vorher)
        if nachher is not None and nachher != vorher:
            with cache_files.atomic_target(ziel) as tmp:
                tmp.write_bytes(nachher)
            return ziel
    elif _video_angaben(src):
        with cache_files.atomic_target(ziel) as tmp:
            _video(src, src.suffix.lower(), tmp)
            if _video_angaben(tmp):
                raise BereinigungFehler("video still carries metadata after the remux")
        return ziel
    with cache_files.atomic_target(_ablage(obj, ".original")) as tmp:
        tmp.write_text("nothing to remove\n")
    return src
