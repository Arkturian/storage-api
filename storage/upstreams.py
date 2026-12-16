"""Photos from a trusted upstream, without a copy of the original (#6448, Projekt 72).

Alex keeps his photo library on studio (Immich). A small read service there
(GoogleFoto) offers ONE album: whatever lies in it is meant for his web pages.
storage-api mirrors that album as public objects:

* The original never leaves studio. The service hands out a web version
  (image: long edge <= 2560 px, upright sRGB, without EXIF/GPS/XMP; video: MP4
  H.264/AAC <= 1080p without metadata). Only that version is kept here, as the
  object's file, so variants, WebP and HLS work as for any object and the page
  keeps working while studio sleeps.
* The album is the release. A sync (``python -m storage.upstreams``, every 5
  minutes) registers new entries, fetches a new version when one changes, and
  takes removed entries off the net: 410, web version, variants and HLS gone,
  the object stays (a re-added entry comes back under the same number).
* Metadata is stripped here a second time, whatever the service sends: an
  image is re-encoded from its pixels, a video remuxed without metadata.

Where an upstream lives is never taken from a request. Each one is a
root-owned file ``STORAGE_UPSTREAMS_DIR/<name>.json`` (https; plain http only
for a service on the core itself at 127.0.0.1 or [::1], #6554):

    {"basis": "https://fotos-quelle.studio.arkturian.com",
     "schluessel": "credential:studio-fotos-bearer",
     "mandant": "arkturian", "besitzer_id": 2}

The client below talks only to that host, over fixed paths, with ids that must
be UUIDs, and follows no redirect. It does not use storage.safe_fetch (that
guard stays exactly as it is for user-supplied URLs and keeps refusing our own
hosts) and adds nothing to STORAGE_OUTBOUND_ALLOW_HOSTS.

Contract of the service (issue #6448, comment 28201):
    GET /v1/freigaben                    {"vollstaendig": true, "eintraege": [{"id", "version", "typ", "name", ...}]}
    GET /v1/freigaben/{id}/bild?kante=N  JPEG or WebP
    GET /v1/freigaben/{id}/video         MP4
    Authorization: Bearer <key>; 404 for everything outside the album; never 200 with a partial list.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

MODE = "upstream"
STATE_OK = "ok"
STATE_ENTZOGEN = "missing"   # same column and value as a vanished reference

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DATEINAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_VERSION_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_BILD_TYPEN = {"JPEG": ("image/jpeg", "jpg"), "WEBP": ("image/webp", "webp")}
_MAX_PIXEL = 50_000_000
_MAX_LISTE = 5 * 1024 * 1024
_MAX_EINTRAEGE = 5000

# Only files owned by these uids configure an upstream (like the view
# assignments of Projekt 67): the agents on the core run as other users.
_VERTRAUTE_UIDS = frozenset({0})

# #6554: an upstream on the core itself may be reached without TLS, but only
# by its literal loopback address. No name (not even "localhost": it is looked
# up, and /etc/hosts can say anything), no other 127/8 address. The traffic
# never leaves the host; everything else stays https.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


class UpstreamFehler(Exception):
    """The upstream did not answer as the contract says. Nothing is changed."""


@dataclass
class Quelle:
    name: str
    basis: str
    schluessel_datei: Path
    mandant: str
    besitzer_id: int
    kante: int = 2560
    max_bild_mb: int = 40
    max_video_mb: int = 2048
    zeitgrenze_s: float = 60.0

    @property
    def sammlung(self) -> str:
        return f"upstream:{self.name}"


def verzeichnis() -> Optional[Path]:
    raw = os.getenv("STORAGE_UPSTREAMS_DIR", "").strip()
    return Path(raw) if raw else None


def _vertrauenswuerdig(path: Path, *, geheim: bool) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if geheim:
        # the key: readable only by its owner (root or the service user)
        return not st.st_mode & 0o077 and st.st_uid in (_VERTRAUTE_UIDS | {os.getuid()})
    return st.st_uid in _VERTRAUTE_UIDS and not st.st_mode & 0o022


def _schluessel_pfad(wert: str) -> Optional[Path]:
    """Where the bearer key lies. `credential:<name>` is a systemd credential
    (LoadCredential= in the sync unit): the key file itself stays root:root
    0600 and is never readable by the service user directly."""
    if wert.startswith("credential:"):
        name = wert.split(":", 1)[1]
        basis = os.getenv("CREDENTIALS_DIRECTORY", "")
        if not basis or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            return None
        return Path(basis) / name
    p = Path(wert)
    return p if p.is_absolute() else None


def lade_quelle(path: Path) -> Quelle:
    """One upstream from its file, or UpstreamFehler with the reason."""
    from storage.references import TENANT_NAME_RE

    name = path.stem
    if path.suffix != ".json" or not _NAME_RE.fullmatch(name):
        raise UpstreamFehler(f"{path.name}: name not allowed")
    if not _vertrauenswuerdig(path, geheim=False):
        raise UpstreamFehler(f"{path.name}: not a regular root-owned file, or writable by others")
    try:
        roh = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UpstreamFehler(f"{path.name}: not readable ({exc})") from exc
    if not isinstance(roh, dict):
        raise UpstreamFehler(f"{path.name}: not an object")
    basis = str(roh.get("basis") or "").rstrip("/")
    teile = urlsplit(basis)
    try:
        teile.port   # a malformed port raises here, not later in the client
    except ValueError as exc:
        raise UpstreamFehler(f"{path.name}: basis has a malformed port") from exc
    schema_ok = teile.scheme == "https" or (teile.scheme == "http" and teile.hostname in _LOOPBACK_HOSTS)
    if (not schema_ok or not teile.hostname or teile.path or teile.query
            or teile.fragment or teile.username or teile.password):
        raise UpstreamFehler(f"{path.name}: basis must be https://host[:port] "
                             "(http only for 127.0.0.1 or [::1]) without path")
    mandant = str(roh.get("mandant") or "")
    if not TENANT_NAME_RE.fullmatch(mandant):
        raise UpstreamFehler(f"{path.name}: mandant not allowed")
    schluessel = _schluessel_pfad(str(roh.get("schluessel") or ""))
    if schluessel is None:
        raise UpstreamFehler(f"{path.name}: schluessel must be credential:<name> or an absolute path")
    try:
        besitzer = int(roh["besitzer_id"])
        kante = int(roh.get("kante", 2560))
        max_bild = int(roh.get("max_bild_mb", 40))
        max_video = int(roh.get("max_video_mb", 2048))
        zeit = float(roh.get("zeitgrenze_s", 60))
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamFehler(f"{path.name}: besitzer_id and limits must be numbers") from exc
    if not (256 <= kante <= 2560 and 1 <= max_bild <= 200 and 1 <= max_video <= 4096 and 1 <= zeit <= 600):
        raise UpstreamFehler(f"{path.name}: limits out of range")
    return Quelle(name, basis, schluessel, mandant, besitzer, kante, max_bild, max_video, zeit)


def quellen() -> List[Quelle]:
    """Every configured upstream; a bad file is logged and left out."""
    d = verzeichnis()
    if d is None or not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        try:
            out.append(lade_quelle(p))
        except UpstreamFehler as exc:
            logger.error("upstream ignored: %s", exc)
    return out


# --- client ------------------------------------------------------------------------

class Client:
    """The only way to the upstream: its configured host, fixed paths, no redirects."""

    def __init__(self, quelle: Quelle, transport: Optional[httpx.BaseTransport] = None):
        self.quelle = quelle
        if not _vertrauenswuerdig(quelle.schluessel_datei, geheim=True):
            raise UpstreamFehler(f"{quelle.name}: key missing or readable by others")
        schluessel = quelle.schluessel_datei.read_text(encoding="utf-8").strip()
        if not schluessel or any(c.isspace() for c in schluessel):
            raise UpstreamFehler(f"{quelle.name}: key file empty or malformed")
        self._http = httpx.Client(base_url=quelle.basis, transport=transport, follow_redirects=False,
                                  timeout=quelle.zeitgrenze_s, trust_env=False,
                                  headers={"Authorization": f"Bearer {schluessel}"})

    def close(self) -> None:
        self._http.close()

    def _holen(self, pfad: str, grenze: int, ziel, params=None) -> httpx.Headers:
        with self._http.stream("GET", pfad, params=params) as r:
            if r.status_code != 200:
                raise UpstreamFehler(f"{self.quelle.name}: GET {pfad} answered {r.status_code}")
            laenge = r.headers.get("content-length")
            if laenge and laenge.isdigit() and int(laenge) > grenze:
                raise UpstreamFehler(f"{self.quelle.name}: {pfad} larger than {grenze} bytes")
            n = 0
            for stueck in r.iter_bytes():
                n += len(stueck)
                if n > grenze:
                    raise UpstreamFehler(f"{self.quelle.name}: {pfad} larger than {grenze} bytes")
                ziel.write(stueck)
            return r.headers

    def liste(self) -> List[dict]:
        buf = io.BytesIO()
        try:
            self._holen("/v1/freigaben", _MAX_LISTE, buf)
            daten = json.loads(buf.getvalue())
        except httpx.HTTPError as exc:
            raise UpstreamFehler(f"{self.quelle.name}: list not reachable ({type(exc).__name__})") from exc
        except ValueError as exc:
            raise UpstreamFehler(f"{self.quelle.name}: list is not JSON") from exc
        if not isinstance(daten, dict) or daten.get("vollstaendig") is not True:
            raise UpstreamFehler(f"{self.quelle.name}: list not marked complete")
        eintraege = daten.get("eintraege")
        if not isinstance(eintraege, list) or len(eintraege) > _MAX_EINTRAEGE:
            raise UpstreamFehler(f"{self.quelle.name}: eintraege missing or too many")
        gesehen, out = set(), []
        for e in eintraege:
            if not (isinstance(e, dict) and isinstance(e.get("id"), str) and _UUID_RE.fullmatch(e["id"])
                    and isinstance(e.get("version"), str) and _VERSION_RE.fullmatch(e["version"])
                    and e.get("typ") in ("bild", "video")) or e["id"] in gesehen:
                # one bad entry makes the list untrustworthy: change nothing
                raise UpstreamFehler(f"{self.quelle.name}: malformed or duplicate entry in the list")
            gesehen.add(e["id"])
            out.append(e)
        return out

    def fassung(self, asset_id: str, typ: str, ziel) -> None:
        if not _UUID_RE.fullmatch(asset_id or ""):
            raise UpstreamFehler(f"{self.quelle.name}: id is not a uuid")
        try:
            if typ == "bild":
                self._holen(f"/v1/freigaben/{asset_id}/bild", self.quelle.max_bild_mb * 1024 * 1024, ziel,
                            params={"kante": self.quelle.kante})
            else:
                self._holen(f"/v1/freigaben/{asset_id}/video", self.quelle.max_video_mb * 1024 * 1024, ziel)
        except httpx.HTTPError as exc:
            raise UpstreamFehler(f"{self.quelle.name}: {asset_id} not reachable ({type(exc).__name__})") from exc


# --- clean web versions -------------------------------------------------------------

def saubere_bildfassung(roh: bytes, kante: int) -> tuple:
    """(bytes, mime, ext, width, height): the image rebuilt from its pixels.

    Whatever the upstream sent, nothing but pixels survives: no EXIF, GPS,
    XMP, ICC or comments. Orientation is applied, the long edge is capped."""
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(roh)) as im:
            fmt = (im.format or "").upper()
            if fmt not in _BILD_TYPEN:
                raise UpstreamFehler(f"image format {fmt or '?'} not allowed (JPEG or WebP)")
            if im.width * im.height > _MAX_PIXEL:
                raise UpstreamFehler("image has too many pixels")
            im = ImageOps.exif_transpose(im)
            mode = "RGBA" if fmt == "WEBP" and "A" in im.getbands() else "RGB"
            im = im.convert(mode)
            if max(im.size) > kante:
                im.thumbnail((kante, kante), Image.Resampling.LANCZOS)
            sauber = Image.frombytes(mode, im.size, im.tobytes())
    except UpstreamFehler:
        raise
    except Exception as exc:  # not decodable: refuse the entry, keep the rest
        raise UpstreamFehler(f"image not decodable ({type(exc).__name__})") from exc
    out = io.BytesIO()
    if fmt == "JPEG":
        sauber.save(out, format="JPEG", quality=90, optimize=True)
    else:
        sauber.save(out, format="WEBP", quality=90)
    mime, ext = _BILD_TYPEN[fmt]
    return out.getvalue(), mime, ext, sauber.width, sauber.height


def saubere_videofassung(roh: Path, ziel: Path) -> None:
    """Remux the MP4 without any metadata, chapters or data streams.

    Refuses what is not the contract (H.264 video, at most 1080p): this side
    never transcodes a large original on the core."""
    def probe(path: Path) -> dict:
        r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                            "-show_format", str(path)], capture_output=True, timeout=120)
        if r.returncode != 0:
            raise UpstreamFehler("video not readable")
        return json.loads(r.stdout or b"{}")

    info = probe(roh)
    videos = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if len(videos) != 1 or videos[0].get("codec_name") != "h264":
        raise UpstreamFehler("video must carry exactly one H.264 stream")
    w, h = int(videos[0].get("width") or 0), int(videos[0].get("height") or 0)
    if not (0 < max(w, h) <= 1920 and 0 < min(w, h) <= 1080):
        raise UpstreamFehler("video larger than 1080p")
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(roh), "-map", "0:v:0", "-map", "0:a:0?",
                        "-c", "copy", "-map_metadata", "-1", "-map_chapters", "-1",
                        "-movflags", "+faststart", "-f", "mp4", str(ziel)],
                       capture_output=True, timeout=600)
    if r.returncode != 0 or not ziel.is_file() or ziel.stat().st_size == 0:
        raise UpstreamFehler("video remux failed")
    tags = probe(ziel).get("format", {}).get("tags", {}) or {}
    if any("location" in k.lower() for k in tags):
        raise UpstreamFehler("video still carries a location after the remux")


# --- objects ------------------------------------------------------------------------

def is_upstream(obj) -> bool:
    return getattr(obj, "storage_mode", None) == MODE


def objekt_datei(obj) -> Path:
    from storage.service import generic_storage
    return Path(generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id))


def _dateiname(eintrag: dict, ext: str) -> str:
    """The object's shown name: the service's neutral one, else built here."""
    name = str(eintrag.get("name") or "")
    stamm = Path(name).stem if _DATEINAME_RE.fullmatch(name) else ""
    if not stamm:
        stamm = f"{'foto' if eintrag['typ'] == 'bild' else 'video'}-{eintrag['id'][:8]}"
    return f"{stamm}.{ext}"


@dataclass
class Fassung:
    """A clean web version on disk, ready to be moved into place."""
    pfad: Path
    mime: str
    ext: str
    checksum: str
    groesse: int
    breite: Optional[int] = None
    hoehe: Optional[int] = None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for stueck in iter(lambda: f.read(1024 * 1024), b""):
            h.update(stueck)
    return h.hexdigest()


def hole_fassung(client: Client, eintrag: dict, arbeit: Path) -> Fassung:
    """Fetch and clean one entry into `arbeit` (a directory of ours)."""
    if eintrag["typ"] == "bild":
        buf = io.BytesIO()
        client.fassung(eintrag["id"], "bild", buf)
        daten, mime, ext, w, h = saubere_bildfassung(buf.getvalue(), client.quelle.kante)
        ziel = arbeit / f"fassung.{ext}"
        ziel.write_bytes(daten)
        return Fassung(ziel, mime, ext, hashlib.sha256(daten).hexdigest(), len(daten), w, h)
    roh = arbeit / "roh.mp4"
    with open(roh, "wb") as f:
        client.fassung(eintrag["id"], "video", f)
    ziel = arbeit / "fassung.mp4"
    saubere_videofassung(roh, ziel)
    roh.unlink()
    return Fassung(ziel, "video/mp4", "mp4", _sha256(ziel), ziel.stat().st_size)


def _hls_weg(obj) -> None:
    from config import settings
    from storage.transcoding_helper import hls_output_dir
    d = hls_output_dir(obj)
    wurzel = Path(settings.STORAGE_UPLOAD_DIR).resolve()
    if d.is_dir() and wurzel in d.resolve().parents:
        shutil.rmtree(d)
    obj.hls_url = None
    obj.transcoding_status = None


async def _veroeffentlichen(db, obj) -> None:
    """Public through the same abuse check as any public upload."""
    from storage import abuse_check
    md = dict(obj.metadata_json or {})
    md.pop("private_media", None)
    obj.metadata_json = md
    db.commit()
    if abuse_check.enforcing():
        await abuse_check.request_public(db, obj, "upstream")
    else:
        obj.is_public = True
        db.commit()
        abuse_check.shadow_soon(obj, "upstream")


def _transkodieren(obj) -> None:
    if (obj.mime_type or "").startswith("video/"):
        from storage.transcoding_helper import enqueue_transcoding
        enqueue_transcoding(obj.id)


async def anlegen(db, quelle: Quelle, eintrag: dict, fassung: Fassung):
    from storage.domain import save_file_and_record
    from storage.service import generic_storage

    spool = generic_storage.stream_dir(quelle.mandant)
    zwischen = spool / f".upstream-{fassung.checksum[:16]}.{fassung.ext}"
    shutil.move(str(fassung.pfad), zwischen)
    with open(zwischen, "rb") as f:
        kopf = f.read(4096)
    obj = await save_file_and_record(
        db, owner_user_id=quelle.besitzer_id, data=b"", original_filename=_dateiname(eintrag, fassung.ext),
        context="upstream", is_public=False, collection_id=quelle.sammlung, storage_mode=MODE,
        tenant_id=quelle.mandant, mime_type=fassung.mime,
        ai_context_metadata={"source": "upstream", "upstream": quelle.name},
        streamed={"src_path": zwischen, "size": fassung.groesse, "checksum": fassung.checksum, "head": kopf},
    )
    obj.upstream_name = quelle.name
    obj.upstream_asset_id = eintrag["id"]
    obj.upstream_version = eintrag["version"]
    obj.reference_state = STATE_OK
    if fassung.breite:
        obj.width, obj.height = fassung.breite, fassung.hoehe
    obj.latitude = obj.longitude = None
    db.commit()
    await _veroeffentlichen(db, obj)
    _transkodieren(obj)
    return obj


async def erneuern(db, obj, eintrag: dict, fassung: Fassung) -> None:
    """New version or back in the album: the new web version replaces the file."""
    from storage.cache_files import atomic_target
    from storage.cache_files import drop_derivatives

    datei = objekt_datei(obj)
    if datei.suffix.lstrip(".") != fassung.ext:
        raise UpstreamFehler(f"{eintrag['id']}: type changed from {datei.suffix} to .{fassung.ext}")
    with atomic_target(datei) as tmp:
        shutil.move(str(fassung.pfad), tmp)
    drop_derivatives(obj)
    _hls_weg(obj)
    obj.checksum, obj.file_size_bytes, obj.mime_type = fassung.checksum, fassung.groesse, fassung.mime
    if fassung.breite:
        obj.width, obj.height = fassung.breite, fassung.hoehe
    obj.upstream_version = eintrag["version"]
    obj.reference_state = STATE_OK
    # New bytes pass the abuse check again: a verdict on the old picture says
    # nothing about the new one ("hit"/"held" stay, an operator decides those).
    if obj.abuse_status not in ("hit", "held"):
        obj.abuse_status = None
    db.commit()
    await _veroeffentlichen(db, obj)
    _transkodieren(obj)


def entziehen(db, obj) -> None:
    """Out of the album: off the net. The object stays, its files go."""
    from storage.cache_files import drop_derivatives

    obj.reference_state = STATE_ENTZOGEN
    obj.is_public = False
    md = dict(obj.metadata_json or {})
    md["private_media"] = True
    obj.metadata_json = md
    db.commit()   # off the net first, then the files
    objekt_datei(obj).unlink(missing_ok=True)
    drop_derivatives(obj)
    _hls_weg(obj)
    db.commit()


# --- sync ---------------------------------------------------------------------------

@dataclass
class Bericht:
    quelle: str
    angelegt: List[int] = field(default_factory=list)
    erneuert: List[int] = field(default_factory=list)
    zurueck: List[int] = field(default_factory=list)
    entzogen: List[int] = field(default_factory=list)
    fehler: List[str] = field(default_factory=list)

    def als_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("quelle", "angelegt", "erneuert", "zurueck", "entzogen", "fehler")}


async def abgleichen(db, quelle: Quelle, *, client: Optional[Client] = None,
                     transport: Optional[httpx.BaseTransport] = None) -> Bericht:
    """Bring the objects of one upstream in line with its album. A list that is
    not complete and well-formed changes nothing; one bad entry is skipped."""
    from models import StorageObject

    bericht = Bericht(quelle.name)
    eigen = client is None
    try:
        client = client or Client(quelle, transport=transport)
        eintraege = client.liste()
    except UpstreamFehler as exc:
        bericht.fehler.append(str(exc))
        if eigen and client is not None:
            client.close()
        return bericht
    try:
        objekte: Dict[str, StorageObject] = {
            o.upstream_asset_id: o for o in db.query(StorageObject).filter(
                StorageObject.storage_mode == MODE, StorageObject.upstream_name == quelle.name,
                StorageObject.tenant_id == quelle.mandant)}
        for e in eintraege:
            obj = objekte.get(e["id"])
            if obj is not None and obj.tombstoned_at is not None:
                continue   # deleted in storage on purpose: the album does not resurrect it
            frisch = (obj is not None and obj.reference_state == STATE_OK
                      and obj.upstream_version == e["version"] and objekt_datei(obj).is_file())
            if frisch:
                if obj.transcoding_status in (None, "nicht_eingerichtet"):
                    # never queued, e.g. because the queue was down in an earlier run
                    try:
                        _transkodieren(obj)
                    except Exception as exc:
                        db.rollback()
                        logger.exception("upstream object %s not queued for HLS", obj.id)
                        bericht.fehler.append(f"{e['id']}: {type(exc).__name__}: {exc}")
                continue
            with tempfile.TemporaryDirectory(prefix="upstream-") as arbeit:
                try:
                    fassung = hole_fassung(client, e, Path(arbeit))
                    if obj is None:
                        bericht.angelegt.append((await anlegen(db, quelle, e, fassung)).id)
                    else:
                        war_weg = obj.reference_state == STATE_ENTZOGEN
                        await erneuern(db, obj, e, fassung)
                        (bericht.zurueck if war_weg else bericht.erneuert).append(obj.id)
                except UpstreamFehler as exc:
                    db.rollback()
                    bericht.fehler.append(f"{e['id']}: {exc}")
                except Exception as exc:  # one entry must not stop the album; the run still ends with an error
                    db.rollback()
                    logger.exception("upstream entry %s failed", e["id"])
                    bericht.fehler.append(f"{e['id']}: {type(exc).__name__}: {exc}")
        im_album = {e["id"] for e in eintraege}
        for asset_id, obj in objekte.items():
            if asset_id not in im_album and obj.reference_state != STATE_ENTZOGEN:
                entziehen(db, obj)
                bericht.entzogen.append(obj.id)
    finally:
        if eigen:
            client.close()
    return bericht


async def alle_abgleichen(db, quellen_liste: Optional[List[Quelle]] = None) -> List[dict]:
    out = []
    for q in quellen() if quellen_liste is None else quellen_liste:
        b = await abgleichen(db, q)
        logger.info("upstream sync %s", b.als_dict())
        out.append(b.als_dict())
    return out


def _main() -> int:  # pragma: no cover - thin CLI wrapper
    import asyncio

    from database import SessionLocal

    db = SessionLocal()
    try:
        berichte = asyncio.run(alle_abgleichen(db))
    finally:
        db.close()
    print(json.dumps(berichte, indent=2))
    return 1 if any(b["fehler"] for b in berichte) else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
