from fastapi import BackgroundTasks
from fastapi import APIRouter, UploadFile, File, Form, Depends, HTTPException, Query, Request, Body, Header
from fastapi.responses import FileResponse
from fastapi.responses import Response
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, not_, and_
from typing import Optional, List, Any, Dict, Tuple
import json
import asyncio
import logging
import os
import re
import hmac
import time
import shutil
import hashlib
import base64
import subprocess
import threading
from pathlib import Path
from io import BytesIO
from datetime import datetime, timezone

from PIL import Image, UnidentifiedImageError
from storage.pillow_plugins import ensure_heif_support

ensure_heif_support()

# Bound concurrent ffmpeg video-frame extractions. get_media_variant is a sync
# endpoint that FastAPI runs in a ~40-thread pool, so a burst of first-load
# thumbnail requests (e.g. a video grid) could spawn dozens of parallel ffmpeg
# processes (~0.5 GB each) and OOM-killed arkserver on 2026-06-04. Cached frames
# bypass ffmpeg entirely; only cache-misses contend for this semaphore.
_FFMPEG_FRAME_SEM = threading.BoundedSemaphore(int(os.getenv("MEDIA_FFMPEG_CONCURRENCY", "3")))
_FFMPEG_FRAME_WAIT = float(os.getenv("MEDIA_FFMPEG_WAIT", "45"))

# --- Audio transcode support (ffmpeg-backed, mirrors the video-frame path) ---
# The media endpoint can re-encode any audio object — or the audio track of a
# video — to a requested container via ?format=<mp3|m4a|aac|ogg|opus|wav|flac>,
# analogous to image ?format=jpg and video ?format=jpg frame extraction. Bounded
# by the same ffmpeg concurrency semaphore as frame extraction and cache-keyed so
# repeat requests never re-run ffmpeg. Without an audio format param, audio is
# served raw (backwards compatible). Codec is the only universal knob; optional
# ?bitrate / ?sample_rate / ?channels tune the output.
#   format -> (ffmpeg codec, file extension, mime type, is_lossy)
_AUDIO_FORMAT_SPEC = {
    "mp3":  ("libmp3lame", "mp3",  "audio/mpeg", True),
    "m4a":  ("aac",        "m4a",  "audio/mp4",  True),
    "aac":  ("aac",        "m4a",  "audio/mp4",  True),
    "ogg":  ("libvorbis",  "ogg",  "audio/ogg",  True),
    "oga":  ("libvorbis",  "ogg",  "audio/ogg",  True),
    "opus": ("libopus",    "opus", "audio/opus", True),
    "wav":  ("pcm_s16le",  "wav",  "audio/wav",  False),
    "flac": ("flac",       "flac", "audio/flac", False),
}


def _transcode_audio(src_path, spec, *, bitrate=None, sample_rate=None, channels=None, cache_path):
    """Re-encode audio (or a video's audio track) to the target codec via ffmpeg.

    Bounded by ``_FFMPEG_FRAME_SEM``. Writes the derivative to ``cache_path``.

    Args:
        src_path: Source media path (audio or video).
        spec: One value from ``_AUDIO_FORMAT_SPEC`` — (codec, ext, mime, is_lossy).
        bitrate: Optional target bitrate for lossy codecs, e.g. ``"192k"``.
        sample_rate: Optional output sample rate in Hz.
        channels: Optional output channel count (1=mono, 2=stereo).
        cache_path: Destination ``Path`` for the encoded file.

    Returns:
        True on success.

    Raises:
        RuntimeError: Concurrency cap hit (caller may fall back to raw), or the
            ffmpeg encode failed (caller should surface it — not silent).
    """
    codec, _ext, _mime_out, is_lossy = spec
    acquired = _FFMPEG_FRAME_SEM.acquire(timeout=_FFMPEG_FRAME_WAIT)
    if not acquired:
        raise RuntimeError("ffmpeg audio-transcode concurrency limit reached")
    try:
        # -vn strips any video stream (so video sources demux to a pure audio file);
        # -threads 1 keeps a burst from saturating the box (same guard as frames).
        cmd = ["ffmpeg", "-nostdin", "-threads", "1", "-y", "-i", str(src_path), "-vn", "-c:a", codec]
        if is_lossy and bitrate:
            cmd += ["-b:a", bitrate]
        if sample_rate:
            cmd += ["-ar", str(sample_rate)]
        if channels:
            cmd += ["-ac", str(channels)]
        # #5290: encode beside the target and move it into place when done.
        try:
            with _cache.atomic_target(cache_path) as tmp:
                result = subprocess.run(cmd + [str(tmp)], capture_output=True, timeout=300)
                if result.returncode != 0:
                    err = (result.stderr or b"")[-400:].decode("utf-8", "replace")
                    raise RuntimeError(f"ffmpeg audio transcode failed (rc={result.returncode}): {err}")
        except OSError as exc:
            raise RuntimeError(f"ffmpeg audio transcode failed: {exc}")
        return True
    finally:
        _FFMPEG_FRAME_SEM.release()


def _audio_cache_path_for(obj, audio_fmt, *, bitrate=None, sample_rate=None, channels=None):
    """Resolve the cache path + output mime for an audio transcode derivative.

    Single source of truth for the audio cache key, shared by the GET media
    handler and the HEAD-intercept middleware in main.py — so a HEAD reports
    the exact file a GET would serve (no "HEAD lies" drift, issue #61 for audio).

    Args:
        obj: The StorageObject (uses ``id`` and ``tenant_id``).
        audio_fmt: Requested target format (e.g. ``"mp3"``).
        bitrate: Normalized bitrate string (lowercased, e.g. ``"192k"``) or None.
        sample_rate: Output sample rate in Hz or None.
        channels: Output channel count or None.

    Returns:
        ``(cache_path, mime_out, ext)`` or ``None`` if ``audio_fmt`` is not a
        known audio target.
    """
    spec = _AUDIO_FORMAT_SPEC.get((audio_fmt or "").lower())
    if not spec:
        return None
    _codec, ext, mime_out, _is_lossy = spec
    br_key = bitrate or "src"
    cache_name = (
        f"aud_{obj.id}_{audio_fmt.lower()}_{br_key}_"
        f"{sample_rate or 'src'}_{channels or 'src'}.{ext}"
    )
    cache_path = generic_storage.webview_dir / (obj.tenant_id or "arkturian") / cache_name
    return cache_path, mime_out, ext

try:
    import fitz  # type: ignore[import]

    PDF_RENDER_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    fitz = None  # type: ignore[assignment]
    PDF_RENDER_AVAILABLE = False

try:
    from cairosvg import svg2png

    CAIROSVG_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    svg2png = None  # type: ignore[assignment]
    CAIROSVG_AVAILABLE = False

DEFAULT_PDF_RENDER_SCALE = 2.0

try:
    import cv2
    import numpy as np
    OPENCV_AVAILABLE = True
except Exception:
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]
    OPENCV_AVAILABLE = False


def _parse_aspect_ratio_value(raw_value: Optional[str]) -> Optional[float]:
    """
    Convert an aspect ratio string (e.g. "1:1" or "1.0") into a float width/height ratio.
    Returns None when the parameter is empty.
    """
    if not raw_value:
        return None
    value = raw_value.strip()
    if not value:
        return None
    try:
        if ":" in value:
            left, right = value.split(":", 1)
            numerator = float(left)
            denominator = float(right)
        else:
            numerator = float(value)
            denominator = 1.0
    except (TypeError, ValueError) as exc:  # pragma: no cover - validation guard
        raise ValueError("expected aspect_ratio like '1:1' or '1.0'") from exc
    if numerator <= 0 or denominator <= 0:
        raise ValueError("aspect_ratio values must be positive")
    return numerator / denominator


def _parse_bg_color_value(raw_value: Optional[str]) -> Optional[tuple]:
    """Parse a hex background color ('fff', 'ffffff', '#f0f0f0', 'ffffff80'
    with alpha) into an RGBA tuple. Returns None when no color was given."""
    if raw_value is None:
        return None
    value = raw_value.strip().lstrip("#").lower()
    if not value:
        return None
    if not re.fullmatch(r"[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8}", value):
        raise ValueError("expected bg_color as hex, e.g. 'ffffff', '#f0f0f0' or 'ffffff80' (with alpha)")
    if len(value) in (3, 4):
        value = "".join(ch * 2 for ch in value)
    r, g, b = int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    a = int(value[6:8], 16) if len(value) == 8 else 255
    return (r, g, b, a)


def _parse_margin_value(raw_value: Optional[str]) -> Optional[tuple]:
    """Parse the margin query param: plain pixels ('32') or percent ('10%',
    relative to the longer image edge). Returns ('px'|'pct', number) or None."""
    if raw_value is None:
        return None
    value = raw_value.strip()
    if not value:
        return None
    try:
        if value.endswith("%"):
            pct = float(value[:-1])
            if not (0 < pct <= 100):
                raise ValueError
            return ("pct", pct)
        px = int(value)
        if not (0 < px <= 4096):
            raise ValueError
        return ("px", px)
    except ValueError as exc:
        raise ValueError("expected margin as pixels ('32', max 4096) or percent ('10%', max 100%)") from exc


def _bg_fill_for_format(target_format: str, bg_rgba: Optional[tuple]) -> tuple:
    """Resolve the canvas fill: explicit bg_color wins; default stays the
    historical behavior (transparent for alpha formats, white for JPEG)."""
    supports_alpha = target_format not in {"jpg", "jpeg"}
    if bg_rgba is not None:
        return bg_rgba if supports_alpha else bg_rgba[:3]
    return (255, 255, 255, 0) if supports_alpha else (255, 255, 255)


def _apply_margin(image: Image.Image, margin_spec: Optional[tuple], target_format: str, bg_rgba: Optional[tuple]) -> Image.Image:
    """Grow the canvas by a uniform margin around the image ('Arbeitsfläche
    vergrößern'), filled with bg_color (default: transparent/white like the
    letterbox). Percent margins are relative to the longer edge."""
    if not margin_spec:
        return image
    width, height = image.size
    if width <= 0 or height <= 0:
        return image
    kind, amount = margin_spec
    margin_px = int(round(max(width, height) * amount / 100.0)) if kind == "pct" else int(amount)
    if margin_px <= 0:
        return image

    supports_alpha = target_format not in {"jpg", "jpeg"}
    canvas_mode = "RGBA" if supports_alpha else "RGB"
    canvas = Image.new(canvas_mode, (width + 2 * margin_px, height + 2 * margin_px), _bg_fill_for_format(target_format, bg_rgba))
    paste_img = image if image.mode == canvas_mode else image.convert(canvas_mode)
    if supports_alpha and paste_img.mode in {"RGBA", "LA"}:
        canvas.paste(paste_img, (margin_px, margin_px), paste_img)
    else:
        canvas.paste(paste_img, (margin_px, margin_px))
    return canvas


def _apply_letterbox_aspect_ratio(image: Image.Image, desired_ratio: Optional[float], target_format: str, bg_rgba: Optional[tuple] = None) -> Image.Image:
    """
    Pad an image to the requested aspect ratio without stretching. Fill is
    bg_rgba when given, else transparent (PNG/WebP) or white (JPEG).
    """
    if not desired_ratio:
        return image

    width, height = image.size
    if width <= 0 or height <= 0:
        return image

    current_ratio = width / height
    if abs(current_ratio - desired_ratio) < 1e-3:
        return image

    if current_ratio > desired_ratio:
        final_width = width
        final_height = max(int(round(width / desired_ratio)), 1)
    else:
        final_height = height
        final_width = max(int(round(height * desired_ratio)), 1)

    supports_alpha = target_format not in {"jpg", "jpeg"}
    canvas_mode = "RGBA" if supports_alpha else "RGB"
    background_color = _bg_fill_for_format(target_format, bg_rgba)
    canvas = Image.new(canvas_mode, (final_width, final_height), background_color)

    paste_img = image
    if paste_img.mode != canvas_mode:
        paste_img = paste_img.convert(canvas_mode)

    offset_x = (final_width - width) // 2
    offset_y = (final_height - height) // 2
    if supports_alpha and paste_img.mode in {"RGBA", "LA"}:
        canvas.paste(paste_img, (offset_x, offset_y), paste_img)
    else:
        canvas.paste(paste_img, (offset_x, offset_y))
    return canvas


def _evict_share_proxy_cache(cache_dir: Path) -> None:
    """Keep /tmp/share_proxy_cache (a RAM-backed tmpfs) bounded: delete oldest
    entries once total size exceeds the cap. Without this the cache grew to
    multiple GB of RAM during a bulk ingest (2026-07-10). Best-effort / never
    raises. Cap via SHARE_PROXY_CACHE_MAX_MB (default 1024)."""
    try:
        cap = int(os.getenv("SHARE_PROXY_CACHE_MAX_MB", "1024")) * 1024 * 1024
        files = [p for p in cache_dir.glob("obj_*") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for p in files:
            if total <= cap:
                break
            try:
                sz = p.stat().st_size
                p.unlink(missing_ok=True)
                total -= sz
            except Exception:
                pass
    except Exception:
        pass


def _resolve_storage_object_path(obj: Any, refresh: bool = False) -> Path:
    """
    Resolve file path for a storage object, handling both local and external URIs.

    Args:
        obj: StorageObject instance
        refresh: If True, clears cache for external URIs

    Returns:
        Path to the file (local or cached external)

    Raises:
        HTTPException: If file cannot be accessed
    """
    # Try local file first
    src_path: Optional[Path] = None
    if obj.object_key:
        src_path = generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id)

    # Handle external URIs if local file doesn't exist
    if (not src_path or not src_path.exists()) and obj.external_uri:
        cache_dir = Path("/tmp/share_proxy_cache")
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"obj_{obj.id}"

        if refresh:
            cache_file.unlink(missing_ok=True)
            meta_candidate = cache_dir / f"obj_{obj.id}.meta"
            meta_candidate.unlink(missing_ok=True)

        # Download if not cached — STREAM to the cache file with a hard size guard.
        # The old client.get().content pulled the whole body into RAM in one shot,
        # and /tmp/share_proxy_cache is a RAM-backed tmpfs, so a 12 GB ZIP
        # mislabeled as image/zip ballooned RSS and OOM-killed uvicorn (2026-07-10).
        # Reject via Content-Length up front, hard-stop the stream if a server
        # omits it, write straight to disk (no full-body copy in RAM), and keep the
        # tmpfs cache bounded.
        if not cache_file.exists():
            _max_bytes = int(os.getenv("EXTERNAL_MAX_FETCH_MB", "100")) * 1024 * 1024
            _evict_share_proxy_cache(cache_dir)
            tmp_file = cache_dir / f"obj_{obj.id}.part"
            try:
                from storage.safe_fetch import safe_client  # #2912
                with safe_client(timeout=30.0) as client:
                    with client.stream("GET", obj.external_uri) as response:
                        if response.status_code != 200:
                            raise HTTPException(
                                status_code=502,
                                detail=f"Failed to fetch external URI: HTTP {response.status_code}"
                            )
                        clen = response.headers.get("content-length")
                        if clen and clen.isdigit() and int(clen) > _max_bytes:
                            raise HTTPException(
                                status_code=413,
                                detail=f"External file too large ({int(clen)} bytes > {_max_bytes})"
                            )
                        total = 0
                        with open(tmp_file, "wb") as fh:
                            for chunk in response.iter_bytes():
                                total += len(chunk)
                                if total > _max_bytes:
                                    raise HTTPException(
                                        status_code=413,
                                        detail=f"External file exceeded {_max_bytes} bytes"
                                    )
                                fh.write(chunk)
                        tmp_file.replace(cache_file)
                        src_path = cache_file
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to fetch external URI: {str(e)}"
                )
            finally:
                try:
                    tmp_file.unlink(missing_ok=True)
                except Exception:
                    pass
        else:
            src_path = cache_file

    # Fallback: reference_path (e.g., SMB mount)
    if (not src_path or not src_path.exists()) and getattr(obj, 'reference_path', None):
        real = _reference_path_at_read(obj)
        if real is not None:
            src_path = real
            if _webseiten.ist_webseite(obj):
                # #6443: a web page file goes out without place and device
                from storage import metadaten
                try:
                    src_path = metadaten.saubere_datei(obj, real)
                except metadaten.BereinigungFehler as exc:
                    logging.getLogger(__name__).error("web page file %s not delivered: %s", obj.id, exc)
                    raise HTTPException(status_code=503, detail={
                        "error": "the file cannot be delivered without its metadata",
                        "code": "metadaten_nicht_entfernt"})

    if not src_path or not src_path.exists():
        raise HTTPException(status_code=404, detail="File not accessible")

    return src_path


def _generate_contour_polygon_from_image(image_path: Path, simplify_factor: float = 0.002) -> Dict[str, Any]:
    """
    Compute contour polygon for an image using OpenCV.

    Args:
        image_path: Path to the image file
        simplify_factor: Douglas-Peucker simplification factor (0.001-0.05, lower = more detail)

    Returns:
        Dictionary with polygon data including points and normalized coordinates
    """
    if not OPENCV_AVAILABLE:
        raise ImportError("OpenCV (cv2) is required for polygon extraction")

    # Load image
    img = cv2.imread(str(image_path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError(f"Failed to load image: {image_path}")

    height, width = img.shape[:2]

    # Handle transparency/alpha channel
    if img.shape[2] == 4:  # Has alpha channel
        # Use alpha channel as mask
        alpha = img[:, :, 3]
        # Threshold alpha to binary mask (non-transparent = foreground)
        _, mask = cv2.threshold(alpha, 1, 255, cv2.THRESH_BINARY)
    else:
        # No alpha - try to detect background by edges
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        # Use Canny edge detection
        edges = cv2.Canny(gray, 50, 150)
        # Dilate edges to close gaps
        kernel = np.ones((5, 5), np.uint8)
        mask = cv2.dilate(edges, kernel, iterations=2)

    # Find contours
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    if not contours:
        # No contours found - return full image rect as polygon
        points = [[0, 0], [width, 0], [width, height], [0, height]]
        normalized_points = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
        return {
            "type": "polygon",
            "width": width,
            "height": height,
            "points": points,
            "normalized_points": normalized_points,
            "point_count": 4,
        }

    # Get largest contour (assume it's the main object)
    largest_contour = max(contours, key=cv2.contourArea)

    # Simplify polygon using Douglas-Peucker algorithm
    epsilon = simplify_factor * cv2.arcLength(largest_contour, True)
    simplified_contour = cv2.approxPolyDP(largest_contour, epsilon, True)

    # Convert to list of [x, y] points
    points = [[int(pt[0][0]), int(pt[0][1])] for pt in simplified_contour]

    # Normalize to 0-1 range
    normalized_points = [
        [pt[0] / width if width > 0 else 0.0, pt[1] / height if height > 0 else 0.0]
        for pt in points
    ]

    return {
        "type": "polygon",
        "width": width,
        "height": height,
        "points": points,
        "normalized_points": normalized_points,
        "point_count": len(points),
    }


def _generate_trim_metadata_from_image(image_path: Path) -> Dict[str, Any]:
    """Compute trim bounds for a given image file."""
    with Image.open(image_path) as img:
        # Convert palette images to RGBA to access alpha channel
        if img.mode in ('P', 'PA'):
            img = img.convert('RGBA')
        width, height = img.size

        def _compute_bbox(image: Image.Image) -> Optional[Tuple[int, int, int, int]]:
            if width == 0 or height == 0:
                return None
            if "A" in image.getbands():
                alpha_bbox = image.getchannel("A").getbbox()
                if alpha_bbox:
                    return alpha_bbox
            gray = image.convert("L")
            mask = gray.point(lambda p: 255 if p < 250 else 0)
            return mask.getbbox()

        bbox = _compute_bbox(img)
        trim_meta: Dict[str, Any] = {
            "width": width,
            "height": height,
            "trim_width": width,
            "trim_height": height,
            "normalized": [0.0, 0.0, 1.0, 1.0],
            "applied": False,
        }

        if bbox:
            x1, y1, x2, y2 = bbox
            x1 = max(0, min(x1, width))
            y1 = max(0, min(y1, height))
            x2 = max(0, min(x2, width))
            y2 = max(0, min(y2, height))
            if x2 > x1 and y2 > y1 and (x1 != 0 or y1 != 0 or x2 != width or y2 != height):
                trim_meta.update({
                    "applied": True,
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                    "trim_width": x2 - x1,
                    "trim_height": y2 - y1,
                    "normalized": [
                        x1 / width if width else 0.0,
                        y1 / height if height else 0.0,
                        x2 / width if width else 1.0,
                        y2 / height if height else 1.0,
                    ],
                })

        # Ensure default coordinates exist even if not applied
        trim_meta.setdefault("x1", 0)
        trim_meta.setdefault("y1", 0)
        trim_meta.setdefault("x2", width)
        trim_meta.setdefault("y2", height)
        return trim_meta


def _render_pdf_page_to_image(pdf_path: Path, output_path: Path, width: Optional[int], height: Optional[int]) -> None:
    if not PDF_RENDER_AVAILABLE:
        raise RuntimeError("PDF rendering support is not available (PyMuPDF missing)")

    with fitz.open(pdf_path) as doc:
        if doc.page_count == 0:
            raise ValueError("PDF contains no pages")

        page = doc.load_page(0)
        rect = page.rect

        zoom_x = DEFAULT_PDF_RENDER_SCALE
        zoom_y = DEFAULT_PDF_RENDER_SCALE

        if width and height:
            zoom_x = max(width / max(rect.width, 1), 0.5)
            zoom_y = max(height / max(rect.height, 1), 0.5)
        elif width:
            zoom_x = zoom_y = max(width / max(rect.width, 1), 0.5)
        elif height:
            zoom_x = zoom_y = max(height / max(rect.height, 1), 0.5)

        pix = page.get_pixmap(matrix=fitz.Matrix(zoom_x, zoom_y), alpha=False)
        with _cache.atomic_target(output_path) as tmp:  # #5290
            pix.save(str(tmp))


_PDF_PREVIEW_VARIANTS = {"thumbnail", "medium"}
_PDF_PREVIEW_FORMATS = {"jpg", "jpeg", "png", "webp"}


def _pdf_preview_requested(*, variant, format, width, height, aspect_ratio, trim, download) -> bool:
    """True when a PDF request asks for an image (page-1 preview), not the file."""
    if download:
        return False
    if (variant or "").strip().lower() in _PDF_PREVIEW_VARIANTS:
        return True
    if (format or "").strip().lower() in _PDF_PREVIEW_FORMATS:
        return True
    return any(x not in (None, "", False) for x in (width, height, aspect_ratio, trim))


def _ensure_pdf_preview(
    obj: "StorageObject",
    pdf_path: Path,
    *,
    width: Optional[int],
    height: Optional[int],
    refresh: bool,
) -> Path:
    tenant_id = getattr(obj, "tenant_id", None) or "arkturian"
    generic_storage.ensure_tenant_directories(tenant_id)
    preview_dir = generic_storage.webview_dir / tenant_id
    base_name = Path(getattr(obj, "object_key", "") or f"obj_{getattr(obj, 'id', 'unknown')}").stem
    size_tag = f"{width or 'auto'}x{height or 'auto'}"
    preview_path = preview_dir / f"pdfpreview_{base_name}_{size_tag}.png"

    if refresh and preview_path.exists():
        preview_path.unlink(missing_ok=True)

    if not _cache.ready(preview_path):
        _render_pdf_page_to_image(pdf_path, preview_path, width, height)

    return preview_path

from database import get_db
from auth import get_current_user, get_current_user_optional, generate_api_key
from storage import cache_files as _cache
from models import StorageObject, StorageObjectResponse, StorageListResponse, User, AsyncTask
from ai_analysis import analyze_content
from config import settings
from pydantic import BaseModel, Field
import httpx
from urllib.parse import urlparse, urlunparse
from fastapi import Security
from fastapi.security.api_key import APIKeyHeader as _APIKeyHeader

from storage.domain import save_file_and_record, update_file_and_record
from storage.service import generic_storage, bulk_delete_objects, GenericStorageService
from storage.external_proxy import fetch_external_file, external_cache
from storage import upstreams as _upstreams
from storage import webseiten as _webseiten
from storage import webseiten_medien as _webseiten_medien  # 7281/N4
from storage.url_builder import build_share_url, build_storage_urls, get_base_url_from_request, with_public_prefix
from storage import abuse_check as _abuse  # #3329 (c)
from storage import references as _references
from admin import routes as admin_routes
from tenancy.config import tenant_id_for_api_key, get_tenant_id, get_tenant_id_optional


def _release_db_before_streaming(func):
    """Close the request's DB session as soon as the handler has built its
    response, i.e. BEFORE the bytes are streamed (Issue #2315).

    FastAPI runs the exit code of `Depends(get_db)` only after the response
    has been sent completely, and nginx proxies this vhost unbuffered. A file
    transfer to a slow, paused or stalled client therefore held one pooled
    DB connection for its whole duration; 60 of them (pool 20 + overflow 40)
    took the whole API down on 2026-10-06. Reproduced with pool 1: a slow
    download made every other request fail with a pool timeout.

    The handlers wrapped here do all DB work before returning and hand back a
    FileResponse/Response that only reads the filesystem, so closing early is
    safe. Session.close() is idempotent; get_db closes again later.
    """
    import functools
    import inspect

    def _close(kwargs):
        db = kwargs.get("db")
        if db is not None:
            try:
                db.close()
            except Exception:
                pass

    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def _async_wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            finally:
                _close(kwargs)
        return _async_wrapper

    @functools.wraps(func)
    def _sync_wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        finally:
            _close(kwargs)
    return _sync_wrapper


def build_hls_url(tenant_id: str, basename: str) -> str:
    """
    Build HLS URL using VOD_BASE_URL from settings.
    Auto-derives vod domain from api-storage domain (e.g., api-storage.arkserver.arkturian.com -> vod.arkserver.arkturian.com)
    """
    from config import settings
    vod_base = settings.VOD_BASE_URL
    return f"{vod_base}/media/{tenant_id}/{basename}/master.m3u8"


from storage import grant_restrict as _grant_restrict  # noqa: E402
from storage import hls_zugang as _hls_zugang  # noqa: E402  #6125
from storage import origin_tenant as _origin_tenant  # noqa: E402
from storage import tenant_wall as _tenant_wall  # noqa: E402
from storage import ki_recht as _ki_recht  # noqa: E402  #4763


def _grant_restriction_gate(request: Request) -> None:
    """#3030: under X-Grant-Scope-Restrict, any route on one object
    (path parameter object_id) answers 404 unless that object is visible to
    the scope. Signed media reads carry their own proof and pass."""
    if not _grant_restrict.current_scope():
        return
    raw = request.path_params.get("object_id")
    if raw is None:
        return
    try:
        oid = int(raw)
    except (TypeError, ValueError):
        return
    # 7128/I4 (G9): a signature lifts this gate only where a route checks it
    # itself, i.e. GET/HEAD of the media route. Before, any ?sig=x let a
    # narrowed caller past the gate on every object route, DELETE and PATCH
    # included, and the route then saw the gateway account as the owner.
    if (request.query_params.get("sig")
            and (request.method or "").upper() in _tenant_wall.READ_METHODS
            and request.scope.get("endpoint") in _SIGNED_MEDIA_ENDPOINTS):
        return  # verified by the media route itself
    # Own short-lived session, never Depends(get_db): a router-wide dependency
    # would hold a pooled session for the whole of every media stream (#2315).
    from database import SessionLocal
    db = SessionLocal()
    try:
        obj = db.query(StorageObject).filter(StorageObject.id == oid).first()
        # #4087: the tenant read opens reads only; a change still needs the grant.
        reading = (request.method or "").upper() in _tenant_wall.READ_METHODS
        # 7128/I4: a share (share:/share-ro:) opens reads only; changes need a
        # binding from the upload or a move.
        ok = (obj is not None and _grant_restrict.allowed(obj, db, tenant=reading, shares=reading)
              and _tenant_wall.may_touch(obj, db, request.method))  # #4007
    finally:
        db.close()
    if not ok:
        raise HTTPException(status_code=404, detail="Not found")


def _sammlung_gate(request: Request) -> None:
    """#5611: a changing call on an object of a reserved collection only with its
    writer key, and the writer key changes nothing else. Reads pass."""
    if (request.method or "").upper() in _tenant_wall.READ_METHODS:
        return
    raw = request.path_params.get("object_id")
    if raw is None:
        return
    try:
        oid = int(raw)
    except (TypeError, ValueError):
        return
    from storage import sammlungen
    # Same session source as the routes (honours dependency overrides, like
    # main._key_limits) and closed before the handler runs (#2315).
    import inspect
    source = request.app.dependency_overrides.get(get_db, get_db)()
    gen = source if inspect.isgenerator(source) else None
    db = next(gen) if gen is not None else source
    try:
        obj = db.query(StorageObject).filter(StorageObject.id == oid).first()
        row = _presented_tenant_key(request, db)
        profile = getattr(row, "route_profile", None)
        if obj is not None or sammlungen.schreibt(profile):
            sammlungen.objekt_pruefen(obj, profile)
    finally:
        if gen is not None:
            gen.close()


router = APIRouter(dependencies=[Depends(_grant_restriction_gate), Depends(_sammlung_gate)])


class BulkDeleteRequest(BaseModel):
    name: Optional[str] = None
    collection_like: Optional[str] = None
    context_like: Optional[str] = None


class TenantDeleteRequest(BaseModel):
    tenant_id: str
    batch_size: Optional[int] = 100
    dry_run: bool = False


class SimilarityResponse(BaseModel):
    """Response for similarity search"""
    query_object_id: int
    similar_objects: List[StorageObjectResponse]
    distances: List[float]
    total_embeddings: int


class SearchResultChunk(BaseModel):
    """A single embedding/chunk match from search"""
    # The matched content
    content: str  # The actual text that matched
    embedding_type: Optional[str] = None  # e.g., "row", "page", "segment"
    embedding_index: Optional[int] = None  # Row number, page number, etc.

    # Chunk metadata
    metadata: Optional[dict] = None  # row_hash, timestamps, etc.

    # Source file context (omitted by default — see include_source_file on /kg/search;
    # a search result only needs content+metadata+distance, and the full object is
    # ~30k chars each which blows response/token budgets for consumers)
    source_file: Optional[StorageObjectResponse] = None

    # Search relevance
    distance: float
    similarity_score: float  # 0-100, higher is better


class KGSearchResponse(BaseModel):
    """Response for text semantic search - returns matching chunks/embeddings"""
    query: str
    results: List[SearchResultChunk]  # Changed from 'items' to 'results' for clarity
    total_embeddings: int


class MediaDerivativeStatus(BaseModel):
    width: int
    quality: int
    format: str
    exists: bool
    size_bytes: Optional[int] = None
    path: Optional[str] = None
    mtime: Optional[str] = None


class MediaCacheStatus(BaseModel):
    object_id: int
    tenant_id: Optional[str] = None
    original_exists: bool
    original_path: Optional[str] = None
    derivatives: List[MediaDerivativeStatus]
    message: Optional[str] = None


class CacheClearResult(BaseModel):
    object_id: int
    success: bool
    files_deleted: int = 0
    message: Optional[str] = None


class CacheClearResponse(BaseModel):
    total_objects: int
    successful: int
    failed: int
    results: List[CacheClearResult]


def _resolve_quality_for_width(width: int) -> int:
    return 85 if width >= 1000 else 75


def _build_derivative_name(base_name: str, width: int, quality: int, fmt: str, trim: bool = False) -> str:
    suffix = fmt.lower()
    if suffix == "jpeg":
        suffix = "jpg"
    if suffix not in {"jpg", "png", "webp"}:
        suffix = "webp"
    edge = max(width, 1)
    trim_token = "_trim" if trim else ""
    return f"web_{base_name}_{edge}e{trim_token}_q{quality}.{suffix}"


@router.get("/cache-status", response_model=List[MediaCacheStatus])
def get_media_cache_status(
    object_ids: List[int] = Query(..., alias="object_id", description="List of storage object IDs"),
    widths: Optional[List[int]] = Query(None, alias="width", description="Derivative widths to inspect"),
    qualities: Optional[List[int]] = Query(None, alias="quality", description="Optional quality overrides"),
    image_format: str = Query("webp", description="Derivative format to inspect"),
    include_original: bool = Query(True, description="Include original file status"),
    reuse_existing: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
):
    # #2914: key required; per object the caller must be allowed to see it,
    # and server paths are shown to operators only.
    show_paths = _is_privileged_admin(current_user, db)
    unique_ids = list(dict.fromkeys(int(oid) for oid in object_ids if int(oid) > 0))
    if not unique_ids:
        raise HTTPException(status_code=400, detail="No valid object IDs provided")

    width_values = [int(w) for w in (widths or [130, 1300]) if int(w) > 0]
    if not width_values:
        raise HTTPException(status_code=400, detail="No valid widths provided")

    quality_overrides: List[int] = []
    if qualities:
        try:
            quality_overrides = [int(q) for q in qualities if int(q) > 0]
        except ValueError as exc:  # pragma: no cover - defensive
            raise HTTPException(status_code=400, detail=f"Invalid quality value: {exc}")

    def _quality_for_index(idx: int, width: int) -> int:
        if quality_overrides:
            if len(quality_overrides) == 1:
                return quality_overrides[0]
            if idx < len(quality_overrides):
                return quality_overrides[idx]
        return _resolve_quality_for_width(width)

    response: List[MediaCacheStatus] = []

    for object_id in unique_ids:
        record = db.query(StorageObject).filter(StorageObject.id == object_id).first()

        if not record:
            response.append(
                MediaCacheStatus(
                    object_id=object_id,
                    tenant_id=None,
                    original_exists=False,
                    original_path=None,
                    derivatives=[],
                    message="Object not found",
                )
            )
            continue

        try:
            _check_media_access(record, current_user, db)
            _allowed = show_paths or not (tenant_id and record.tenant_id and record.tenant_id != tenant_id)
        except HTTPException:
            _allowed = False
        if not _allowed:
            response.append(
                MediaCacheStatus(
                    object_id=object_id,
                    tenant_id=None,
                    original_exists=False,
                    original_path=None,
                    derivatives=[],
                    message="Object not found",
                )
            )
            continue

        derivatives: List[MediaDerivativeStatus] = []
        base_name = Path(record.object_key).stem if record.object_key else f"ext_{object_id}"
        tenant_slug = record.tenant_id or tenant_id or ""

        for idx, width in enumerate(width_values):
            quality_value = _quality_for_index(idx, width)
            derivative_name = _build_derivative_name(base_name, width, quality_value, image_format)

            candidate_paths = [generic_storage.webview_dir / derivative_name]
            if tenant_slug:
                candidate_paths.append(generic_storage.webview_dir / tenant_slug / derivative_name)

            exists = False
            size_bytes = None
            mtime_iso = None
            resolved_path = None

            for candidate in candidate_paths:
                if candidate.exists():
                    exists = True
                    resolved_path = str(candidate)
                    try:
                        stats = candidate.stat()
                        size_bytes = stats.st_size
                        mtime_iso = datetime.fromtimestamp(stats.st_mtime).isoformat()
                    except Exception:
                        pass
                    break

            derivatives.append(
                MediaDerivativeStatus(
                    width=width,
                    quality=quality_value,
                    format=image_format.lower(),
                    exists=exists,
                    size_bytes=size_bytes,
                    path=resolved_path if show_paths else None,
                    mtime=mtime_iso,
                )
            )

        original_exists = False
        original_path = None
        message = None

        if include_original:
            if record.object_key:
                original_path = str(generic_storage.absolute_path_for_key(record.object_key, record.tenant_id or tenant_slug or "arkturian"))
                original_exists = Path(original_path).exists()
            elif record.external_uri:
                original_path = record.external_uri
                original_exists = False
                message = "Object uses external URI"

        response.append(
            MediaCacheStatus(
                object_id=object_id,
                tenant_id=record.tenant_id,
                original_exists=original_exists,
                original_path=original_path if show_paths else None,
                derivatives=derivatives,
                message=message,
            )
        )

    return response


@router.post("/media/clear-cache", response_model=CacheClearResponse)
def clear_media_cache(
    object_ids: List[int] = Query(..., alias="object_id", description="List of storage object IDs to clear cache for"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
):
    """
    Clear cached derivatives for one or more storage objects.

    This endpoint removes all cached derivative images (thumbnails, web-optimized versions, etc.)
    for the specified storage object IDs. Original files are not affected.

    Args:
        object_ids: List of storage object IDs to clear cache for

    Returns:
        CacheClearResponse with detailed results for each object
    """
    unique_ids = list(dict.fromkeys(int(oid) for oid in object_ids if int(oid) > 0))
    if not unique_ids:
        raise HTTPException(status_code=400, detail="No valid object IDs provided")

    results: List[CacheClearResult] = []
    successful = 0
    failed = 0

    for object_id in unique_ids:
        files_deleted = 0
        message = None
        success = True

        try:
            # Get the storage object
            record = db.query(StorageObject).filter(StorageObject.id == object_id).first()

            if not record:
                results.append(
                    CacheClearResult(
                        object_id=object_id,
                        success=False,
                        files_deleted=0,
                        message="Object not found",
                    )
                )
                failed += 1
                continue

            # #2914: deleting derivatives is a write -> owner or operator only.
            if not (
                getattr(record, "owner_user_id", None) == getattr(current_user, "id", None)
                or _is_privileged_admin(current_user, db)
            ):
                results.append(
                    CacheClearResult(
                        object_id=object_id,
                        success=False,
                        files_deleted=0,
                        message="Object not found",
                    )
                )
                failed += 1
                continue

            # Build derivative name pattern
            base_name = Path(record.object_key).stem if record.object_key else f"ext_{object_id}"
            tenant_slug = record.tenant_id or tenant_id or ""

            # Search patterns for derivative files
            # Format: web_{basename}_{width}e_q{quality}.{format}
            patterns = [
                f"web_{base_name}_*",
            ]

            # Check in webview directory and tenant subdirectory
            search_paths = [generic_storage.webview_dir]
            if tenant_slug:
                search_paths.append(generic_storage.webview_dir / tenant_slug)

            for search_path in search_paths:
                if not search_path.exists():
                    continue

                for pattern in patterns:
                    for file_path in search_path.glob(pattern):
                        try:
                            if file_path.is_file():
                                file_path.unlink()
                                files_deleted += 1
                        except Exception as e:
                            # Log but continue with other files
                            pass

            if files_deleted > 0:
                message = f"Cleared {files_deleted} cached derivative(s)"
            else:
                message = "No cached derivatives found"

            results.append(
                CacheClearResult(
                    object_id=object_id,
                    success=True,
                    files_deleted=files_deleted,
                    message=message,
                )
            )
            successful += 1

        except Exception as e:
            results.append(
                CacheClearResult(
                    object_id=object_id,
                    success=False,
                    files_deleted=0,
                    message=f"Error: {str(e)}",
                )
            )
            failed += 1

    return CacheClearResponse(
        total_objects=len(unique_ids),
        successful=successful,
        failed=failed,
        results=results,
    )


@router.get("/similar/{object_id}", response_model=SimilarityResponse)
async def find_similar_objects(
    object_id: int,
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Find semantically similar storage objects.

    Uses vector embeddings to find objects with similar semantic content.
    Requires that the object has been analyzed with AI (analyze=true during upload).

    Args:
        object_id: ID of the storage object to find similar items for
        limit: Maximum number of similar objects to return (1-50)

    Returns:
        SimilarityResponse with similar objects and their similarity scores
    """
    # Verify object exists and user has access
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Storage object not found")

    # Check access (owner or public)
    if obj.owner_user_id != current_user.id and not obj.is_public:
        if not _is_privileged_admin(current_user, db):
            raise HTTPException(status_code=403, detail="Access denied")

    try:
        from knowledge_graph.pipeline import kg_pipeline

        # Build tenant-aware where filter for vector search
        where = None
        try:
            if _is_privileged_admin(current_user, db):
                where = None
            else:
                # The vector collection is already per tenant. Its "tenant_id"
                # metadata is the owner's e-mail DOMAIN, so filtering on it made
                # every @gmail.com owner one company (#2998). Narrow candidates
                # to what the caller may see; the DB row below stays the judge.
                where = {"$or": [{"owner_user_id": current_user.id}, {"is_public": True}]}
        except Exception:
            where = None

        # Find similar objects using KG with where filter (tenant-specific collection)
        similar_results = await kg_pipeline.find_similar_objects(object_id, limit, where=where, tenant_id=tenant_id)

        if not similar_results:
            return SimilarityResponse(
                query_object_id=object_id,
                similar_objects=[],
                distances=[],
                total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"]
            )

        # Fetch full storage objects for the similar results (with owner email)
        similar_ids = [r["object_id"] for r in similar_results]
        base_q = db.query(StorageObject, User.email.label('owner_email')).outerjoin(User, StorageObject.owner_user_id == User.id).filter(
            StorageObject.id.in_(similar_ids),
            StorageObject.tenant_id == tenant_id
        )

        # Access control as on /storage/media and /kg/search: owner, public, or
        # operator. It used to also admit every object whose owner's e-mail
        # ended in the caller's domain — for @gmail.com that was every private
        # object of every freemail customer (#2998, Befund 84).
        if not _is_privileged_admin(current_user, db):
            base_q = base_q.filter(or_(
                StorageObject.owner_user_id == current_user.id,
                StorageObject.is_public.is_(True),
            ))

        rows = [row for row in base_q.all() if _row_visible(row[0], current_user, db)]

        # Create a map for quick lookup (rows are tuples of (StorageObject, owner_email))
        objects_map = {row[0].id: row[0] for row in rows}

        # Order objects according to similarity results
        ordered_objects = []
        distances = []
        for result in similar_results:
            obj_id = result["object_id"]
            if obj_id in objects_map:
                ordered_objects.append(objects_map[obj_id])
                distances.append(result["distance"])

        return SimilarityResponse(
            query_object_id=object_id,
            similar_objects=[StorageObjectResponse.from_orm(obj) for obj in ordered_objects],
            distances=distances,
            total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"]
        )

    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        print(f"❌ Similarity search error: {e}")
        raise HTTPException(status_code=500, detail=f"Similarity search failed: {str(e)}")


@router.get("/kg/stats")
async def get_kg_stats(
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Get knowledge graph statistics for the current tenant.

    Uses tenant-specific collection based on API key mapping.
    Returns statistics about the knowledge graph including total embeddings
    and collection name for the authenticated tenant.

    Returns:
        Statistics about the knowledge graph:
        - status: "ok" if successful
        - total_embeddings: Number of embeddings in tenant's collection
        - collection: Name of the tenant's ChromaDB collection
    """
    try:
        from knowledge_graph.pipeline import kg_pipeline
        stats = kg_pipeline.get_stats(tenant_id=tenant_id)

        return {
            "status": "ok",
            "total_embeddings": stats["total_embeddings"],
            "collection": stats["collection"]
        }
    except Exception as e:
        print(f"❌ KG stats error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get KG stats: {str(e)}")


@router.get("/kg/health")
async def kg_health_check(
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Health check for knowledge graph system for the current tenant.

    Uses tenant-specific collection based on API key mapping.
    Returns health status including OpenAI configuration, ChromaDB connectivity,
    and statistics for the authenticated tenant's collection.
    """
    try:
        import os
        # #4830: never import knowledge_graph.pipeline here. It imports
        # embedding_service, which builds the OpenAI client at import time, so
        # without a key the route crashed before reaching the degraded branch.
        # The vector store alone gives the same numbers as pipeline.get_stats.
        from knowledge_graph.vector_store import get_vector_store

        openai_configured = bool(os.getenv("OPENAI_API_KEY"))
        _store = get_vector_store(tenant_id=tenant_id)
        stats = {"total_embeddings": _store.count(), "collection": _store.collection_name}

        # Import ONLY when configured: embedding_service builds an OpenAI client
        # at import time and raises "Missing credentials" without a key. That
        # exception used to land in the generic handler below, so an instance
        # without the (optional) key reported a bare "unhealthy" plus a raw SDK
        # message — and the openai_configured field meant to describe exactly
        # this case was never reached. Cloud hit it on agentos1 after the tenant
        # rollout (2026-09-05) and had to judge from the raw text whether the
        # store was broken. It is not: upload, delivery and variants work fine
        # without a key; only embeddings do. Say that instead.
        embedding_model = vector_dimensions = None
        if openai_configured:
            from knowledge_graph.embedding_service import embedding_service as _emb
            embedding_model = _emb.model
            vector_dimensions = _emb.dimensions

        return {
            "status": "healthy" if openai_configured else "degraded",
            "total_embeddings": stats["total_embeddings"],
            "vector_store": stats["collection"],
            "openai_configured": openai_configured,
            "embedding_model": embedding_model,
            "vector_dimensions": vector_dimensions,
            "detail": None if openai_configured else (
                "OPENAI_API_KEY is not set — embeddings and semantic search are "
                "unavailable. Storage itself (upload, delivery, variants) is "
                "unaffected."
            ),
        }
    except Exception as e:
        print(f"❌ KG health check error: {e}")
        return {
            "status": "unhealthy",
            "error": str(e)
        }


@router.get("/kg/search", response_model=KGSearchResponse)
async def kg_text_search(
    query: str = Query(..., description="Text to search by"),
    limit: int = Query(10, ge=1, le=50),
    collection_like: Optional[str] = Query(None, description="Optional filter: collection id contains"),
    mine: bool = False,
    include_source_file: bool = Query(False, description="Include the full source StorageObject per result. Default off = slim response (content+metadata+distance only); the full object is ~30k chars each and blows token budgets. Fetch /objects/{id} if you need it."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Semantic search across assets by text query using the Knowledge Graph vector store.

    Scope default is tenant-wide (`mine=false`) — the vector collection is already
    tenant-isolated (tenant_{id}_knowledge), so owner-scoping (`mine=true`) is opt-in
    for "only my own objects". A shared catalog KG must be searchable across the
    tenant regardless of which key ingested the objects.

    Scoping:
    - Admin: global unless mine=true, then owner-only
    - Non-admin: tenant-scoped by API key (preferred), else owner email domain; if mine=true, owner-only
    """
    try:
        from knowledge_graph.embedding_service import embedding_service
        from knowledge_graph.vector_store import get_vector_store
        from knowledge_graph.pipeline import kg_pipeline

        # Get tenant-specific vector store
        tenant_vector_store = get_vector_store(tenant_id=tenant_id)

        # Build metadata filter for vector store
        where: Optional[dict] = None
        if _is_privileged_admin(current_user, db):
            if mine:
                where = {"owner_user_id": current_user.id}
            else:
                where = None
        else:
            # Prefer tenant from API key mapping; fallback to email domain
            tenant_from_key = tenant_id_for_api_key(api_key_header)
            tenant_email_domain = None
            try:
                if getattr(current_user, "email", None) and "@" in current_user.email:
                    tenant_email_domain = current_user.email.split("@", 1)[1].strip().lower()
            except Exception:
                tenant_email_domain = None

            if mine:
                where = {"owner_user_id": current_user.id}
            else:
                tenant_scope = tenant_from_key or tenant_email_domain
                where = {"tenant_id": tenant_scope} if tenant_scope else {"owner_user_id": current_user.id}

        # Optional collection filter: add to metadata filter if provided
        if collection_like:
            # Chroma where doesn't support ilike contains directly; skip in vector query and post-filter by DB below
            pass

        # Generate query embedding and search in tenant-specific collection
        vector = await embedding_service.generate_embedding(query)
        vs_results = tenant_vector_store.search_by_text(query_text=query, query_embedding=vector, limit=limit, filters=where)

        if not vs_results:
            return KGSearchResponse(query=query, results=[], total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"])  # type: ignore

        # Get unique object IDs to fetch source files
        unique_object_ids = list(set(r["object_id"] for r in vs_results))

        # Fetch storage objects and enforce access
        q = db.query(StorageObject, User.email.label('owner_email')).outerjoin(User, StorageObject.owner_user_id == User.id).filter(
            StorageObject.id.in_(unique_object_ids),
            StorageObject.tenant_id == tenant_id
        )
        if collection_like:
            like = f"%{collection_like}%"
            q = q.filter(StorageObject.collection_id.ilike(like))

        rows = q.all()
        allowed_ids = set()
        objects_map = {}
        for so, owner_email in rows:
            # Access control: allow owner, public, or admin
            try:
                if not _row_visible(so, current_user, db):
                    continue
            except Exception:
                continue  # fail closed (#2282): an access check that throws must not admit the row
            allowed_ids.add(so.id)
            # Only serialize the (heavy, ~30k-char) full object when explicitly requested.
            if include_source_file:
                resp = StorageObjectResponse.from_orm(so)
                resp.owner_email = owner_email
                objects_map[so.id] = resp

        # Build chunk-level results
        results: List[SearchResultChunk] = []
        for r in vs_results:
            object_id = r["object_id"]
            if object_id not in allowed_ids:
                continue  # Skip if no access

            # Extract chunk data
            content = r.get("document", "")
            metadata = r.get("metadata", {})
            distance = r["distance"]

            # Calculate similarity score (0-100, higher is better)
            # Distance of 0 = 100% similar, distance of 2 = 0% similar
            similarity_score = max(0, min(100, (1 - distance / 2) * 100))

            # Build result chunk
            chunk = SearchResultChunk(
                content=content,
                embedding_type=metadata.get("embedding_type"),
                embedding_index=metadata.get("embedding_index"),
                metadata=metadata,
                source_file=(objects_map.get(object_id) if include_source_file else None),
                distance=distance,
                similarity_score=round(similarity_score, 1)
            )
            results.append(chunk)

        return KGSearchResponse(query=query, results=results, total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"])  # type: ignore

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ KG text search error: {e}")
        raise HTTPException(status_code=500, detail=f"KG search failed: {str(e)}")


@router.get("/kg/vibe-search", response_model=KGSearchResponse)
async def kg_vibe_search(
    query: str = Query(..., description="Vibe/style/mood query (e.g., 'aggressive racing style')"),
    limit: int = Query(10, ge=1, le=50),
    collection_like: Optional[str] = Query(None),
    mine: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Advanced vibe/style-based semantic search with GPT-4 re-ranking.

    This endpoint combines:
    1. Vector search for candidate products (top 30)
    2. GPT-4 analysis of AI metadata for intelligent re-ranking
    3. Returns products that best match the vibe/style/mood query

    Perfect for queries like:
    - "aggressive racing style"
    - "minimal professional setup"
    - "wild downhill aesthetic"
    - "dark skull theme"
    """
    try:
        from knowledge_graph.embedding_service import embedding_service
        from knowledge_graph.vector_store import get_vector_store
        from knowledge_graph.pipeline import kg_pipeline
        from openai import AsyncOpenAI
        import os

        # STEP 1: Vector search for candidates (cast wider net)
        candidate_limit = min(30, limit * 3)
        tenant_vector_store = get_vector_store(tenant_id=tenant_id)

        # Build metadata filter
        where: Optional[dict] = None
        if _is_privileged_admin(current_user, db):
            if mine:
                where = {"owner_user_id": current_user.id}
        else:
            tenant_from_key = tenant_id_for_api_key(api_key_header)
            tenant_email_domain = None
            try:
                if getattr(current_user, "email", None) and "@" in current_user.email:
                    tenant_email_domain = current_user.email.split("@", 1)[1].strip().lower()
            except Exception:
                tenant_email_domain = None

            if mine:
                where = {"owner_user_id": current_user.id}
            else:
                tenant_scope = tenant_from_key or tenant_email_domain
                where = {"tenant_id": tenant_scope} if tenant_scope else {"owner_user_id": current_user.id}

        # Vector search
        vector = await embedding_service.generate_embedding(query)
        vs_results = tenant_vector_store.search_by_text(query_text=query, query_embedding=vector, limit=candidate_limit, filters=where)

        if not vs_results or len(vs_results) < 2:
            # Not enough candidates for re-ranking, return regular results
            return KGSearchResponse(query=query, results=[], total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"])  # type: ignore

        # Get unique object IDs
        unique_object_ids = list(set(r["object_id"] for r in vs_results))

        # STEP 2: Fetch storage objects with AI metadata
        q = db.query(StorageObject, User.email.label('owner_email')).outerjoin(User, StorageObject.owner_user_id == User.id).filter(
            StorageObject.id.in_(unique_object_ids),
            StorageObject.tenant_id == tenant_id
        )
        if collection_like:
            like = f"%{collection_like}%"
            q = q.filter(StorageObject.collection_id.ilike(like))

        rows = q.all()

        # Build objects map with access control
        objects_map = {}
        candidates_for_gpt = []

        for so, owner_email in rows:
            # Access control
            try:
                if not _row_visible(so, current_user, db):
                    continue
            except Exception:
                continue  # fail closed (#2282): an access check that throws must not admit the row

            objects_map[so.id] = (so, owner_email)

            # Extract AI metadata for GPT-4
            metadata = so.ai_context_metadata or {}
            product_info = {
                "object_id": so.id,
                "title": so.ai_title or so.title or "Unknown",
                "style": metadata.get("product_analysis", {}).get("style"),
                "mood": metadata.get("visual_analysis", {}).get("aesthetics", {}).get("mood"),
                "aesthetic": metadata.get("visual_analysis", {}).get("aesthetics", {}).get("aestheticStyle"),
                "visual_harmony": metadata.get("layout_intelligence", {}).get("visualHarmonyTags", []),
                "emotional_appeal": metadata.get("semantic_properties", {}).get("emotionalAppeal", []),
                "brand_perception": metadata.get("semantic_properties", {}).get("brandPerception"),
                "keywords": metadata.get("semantic_properties", {}).get("keywords", [])[:15],  # Limit keywords
            }
            candidates_for_gpt.append(product_info)

        if not candidates_for_gpt:
            return KGSearchResponse(query=query, results=[], total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"])  # type: ignore

        # STEP 3: GPT-4 Re-Ranking
        openai_client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        gpt_prompt = f"""You are an expert at matching products to style/vibe/mood queries.

User query: "{query}"

Analyze these products and rank them by how well they match the query's vibe/style/mood.
Consider: style attributes, mood, aesthetics, emotional appeal, visual themes.

Products:
{json.dumps(candidates_for_gpt, indent=2, ensure_ascii=False)}

Return ONLY a JSON array of object_ids in ranked order (best matches first), limited to top {limit}.
Format: {{"ranked_ids": [123, 456, 789, ...]}}
"""

        gpt_response = await openai_client.chat.completions.create(
            model="gpt-4o-mini",  # Fast and cheap for re-ranking
            messages=[
                {"role": "system", "content": "You are a product ranking expert. Return only valid JSON."},
                {"role": "user", "content": gpt_prompt}
            ],
            temperature=0.3,
            max_tokens=500
        )

        # Parse GPT-4 response
        try:
            gpt_result = json.loads(gpt_response.choices[0].message.content)
            ranked_ids = gpt_result.get("ranked_ids", [])
        except Exception as e:
            print(f"⚠️ GPT-4 response parsing failed: {e}")
            # Fallback to vector search order
            ranked_ids = unique_object_ids[:limit]

        # STEP 4: Build final results in ranked order
        results: List[SearchResultChunk] = []
        for idx, object_id in enumerate(ranked_ids):
            if object_id not in objects_map:
                continue

            so, owner_email = objects_map[object_id]

            # Find original vector search result for distance
            vs_result = next((r for r in vs_results if r["object_id"] == object_id), None)
            distance = vs_result["distance"] if vs_result else 1.0
            similarity_score = max(0, min(100, (1 - distance / 2) * 100))

            # Boost similarity score based on GPT-4 ranking
            rank_boost = (len(ranked_ids) - idx) / len(ranked_ids) * 20  # Up to +20%
            adjusted_similarity = min(100, similarity_score + rank_boost)

            resp = StorageObjectResponse.from_orm(so)
            resp.owner_email = owner_email

            # Get embedding text from vector result
            content = vs_result.get("document", "") if vs_result else ""
            metadata_dict = vs_result.get("metadata", {}) if vs_result else {}

            chunk = SearchResultChunk(
                content=content,
                embedding_type=metadata_dict.get("embedding_type"),
                embedding_index=metadata_dict.get("embedding_index"),
                metadata=metadata_dict,
                source_file=resp,
                distance=distance,
                similarity_score=round(adjusted_similarity, 1)
            )
            results.append(chunk)

        return KGSearchResponse(query=query, results=results, total_embeddings=kg_pipeline.get_stats(tenant_id=tenant_id)["total_embeddings"])  # type: ignore

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Vibe search error: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Vibe search failed: {str(e)}")


@router.post("/kg/embed/{object_id}")
async def regenerate_embedding(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Regenerate embedding for a single storage object.

    This endpoint:
    1. Fetches the storage object with AI metadata
    2. Generates new embedding text using create_embedding_text()
    3. Creates new 3072-dim vector using OpenAI
    4. Updates ChromaDB with new embedding

    Use this after updating the create_embedding_text() function to regenerate
    embeddings with richer semantic data.
    """
    # Fetch storage object
    storage_obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()

    if not storage_obj:
        raise HTTPException(status_code=404, detail="Storage object not found")
    _refuse_encrypted(storage_obj)

    # Access control - only owner or admin
    if storage_obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        # Get tenant-specific vector store
        tenant_vector_store = get_vector_store(tenant_id=tenant_id)

        # Create new embedding text using updated create_embedding_text()
        embedding_text = embedding_service.create_embedding_text(storage_obj)

        if not embedding_text or len(embedding_text.strip()) < 10:
            raise HTTPException(
                status_code=400,
                detail="Cannot generate embedding: insufficient metadata"
            )

        # Generate new embedding vector
        embedding_vector_list = await embedding_service.generate_embedding(embedding_text)

        # Create EmbeddingVector object
        from knowledge_graph.models import EmbeddingVector
        embedding_vector = EmbeddingVector(
            object_id=storage_obj.id,
            vector=embedding_vector_list,
            embedding_text=embedding_text,
            metadata={
                "title": storage_obj.ai_title or storage_obj.title,
                "ai_category": storage_obj.ai_category,
                "tenant_id": tenant_id,
                "updated_at": str(storage_obj.updated_at)
            }
        )

        # Update or create embedding in ChromaDB
        tenant_vector_store.upsert_embedding(embedding_vector)

        return {
            "status": "success",
            "object_id": storage_obj.id,
            "embedding_text_length": len(embedding_text),
            "embedding_preview": embedding_text[:200] + "..." if len(embedding_text) > 200 else embedding_text,
            "vector_dimensions": len(embedding_vector),
            "message": "Embedding regenerated successfully"
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Embedding regeneration error for object {object_id}: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Embedding regeneration failed: {str(e)}")


@router.get("/proxy/{object_id}")
@_release_db_before_streaming
async def proxy_external_file(
    object_id: int,
    no_cache: bool = Query(False, description="Bypass cache and fetch fresh from source"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Transparent proxy for external storage objects.

    Fetches file from external URI (storage_mode="external") with LRU caching.
    Returns the file data with appropriate headers.

    Access control:
    - Owner can always access
    - Public files accessible to all
    - Admin can access all

    Cache configuration (via environment):
    - EXTERNAL_CACHE_DIR: Cache directory
    - EXTERNAL_CACHE_MAX_SIZE_MB: Max cache size (default: 500MB)
    - EXTERNAL_CACHE_MAX_FILES: Max cached files (default: 1000)
    - EXTERNAL_CACHE_TTL_HOURS: Cache TTL (default: 24h)
    """
    # Fetch storage object
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Storage object not found")

    # Safety quarantine — same policy as /storage/media
    _check_quarantine(obj, current_user, db)

    # Access control
    if not obj.is_public:
        if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
            raise HTTPException(status_code=403, detail="Access denied")

    # Check if it's an external object
    if obj.storage_mode != "external" or not obj.external_uri:
        raise HTTPException(
            status_code=400,
            detail=f"Object {object_id} is not an external storage object (mode: {obj.storage_mode})"
        )

    try:
        # Fetch file with caching
        file_data, metadata = await fetch_external_file(obj.external_uri, use_cache=not no_cache)

        # Increment download counter
        obj.download_count += 1
        db.commit()

        # Return file with proper headers
        headers = {
            'Content-Type': metadata.get('content-type', obj.mime_type or 'application/octet-stream'),
            'Content-Length': str(len(file_data)),
            'X-Storage-Mode': 'external-proxy',
            'X-Cache': 'HIT' if not no_cache else 'BYPASS',
            'X-External-URI': obj.external_uri[:100],  # Truncated for security
        }

        # Add cache headers if available
        if metadata.get('etag'):
            headers['ETag'] = metadata['etag']
        if metadata.get('last-modified'):
            headers['Last-Modified'] = metadata['last-modified']

        return Response(
            content=file_data,
            media_type=headers['Content-Type'],
            headers=headers
        )

    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch external file: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Proxy error: {str(e)}"
        )


@router.get("/proxy/stats")
def get_proxy_cache_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get external proxy cache statistics.

    Admin-only endpoint to monitor cache performance.
    """
    if not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Admin access required")

    return external_cache.get_stats()


@router.post("/bulk-delete")
def bulk_delete_filtered_objects(
    payload: BulkDeleteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Deletes all storage objects matching the provided filters."""
    try:
        deleted_count = bulk_delete_objects(
            db,
            name=payload.name,
            collection_like=payload.collection_like,
            context_like=payload.context_like,
            current_user=current_user
        )
        return {"deleted_count": deleted_count, "message": f"{deleted_count} items deleted successfully."}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=500, detail="bulk delete failed")


@router.post("/admin/clean-tenant")
def clean_tenant_objects_endpoint(
    payload: TenantDeleteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_bulk_admin(current_user, db)

    result = _clean_tenant_objects(
        db,
        payload.tenant_id,
        current_user,
        batch_size=payload.batch_size or 100,
        dry_run=payload.dry_run,
    )
    result.setdefault(
        "message",
        "Dry run complete. No data deleted." if payload.dry_run else "Tenant cleaned successfully.",
    )
    return result


@router.post("/admin/delete-tenant")
def delete_tenant_objects(
    payload: TenantDeleteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Deprecated: use /storage/admin/clean-tenant."""
    _require_bulk_admin(current_user, db)

    result = _clean_tenant_objects(
        db,
        payload.tenant_id,
        current_user,
        batch_size=payload.batch_size or 100,
        dry_run=payload.dry_run,
    )
    result["message"] = "Deprecated endpoint. Use /storage/admin/clean-tenant."
    return result



def _hydrate_storage_urls(response_obj, storage_obj, request) -> None:
    """Fill computed file_url/thumbnail_url/webview_url on a response model the same
    way the GET/list handlers do. Write endpoints (upload/fetch/analyze/replace/
    update) return a raw `from_orm` row whose file_url column is empty — the URLs
    are built per-request from the host, not stored — so without this the caller
    gets file_url="" until a follow-up GET (reported by AiApi 2026-06-11). The
    request-derived base_url is required: a config fallback would hand out
    cross-host URLs that 404 against the wrong instance's DB."""
    try:
        base_url = get_base_url_from_request(request)
        urls = build_storage_urls(
            object_id=storage_obj.id,
            tenant_id=storage_obj.tenant_id,
            checksum=storage_obj.checksum,
            metadata_json=storage_obj.metadata_json,
            base_url=base_url,
            storage_mode=storage_obj.storage_mode,
            stored_file_url=storage_obj.file_url if storage_obj.file_url else None,
            mime_type=storage_obj.mime_type,
        )
        response_obj.file_url = urls["file_url"]
        response_obj.thumbnail_url = urls["thumbnail_url"]
        response_obj.webview_url = urls["webview_url"]
        response_obj.share_url = build_share_url(storage_obj.id, storage_obj.original_filename, bool(storage_obj.is_public), storage_obj.checksum)
    except Exception as _e:
        logging.getLogger("gunicorn.error").warning(
            f"_hydrate_storage_urls failed for obj {getattr(storage_obj, 'id', None)}: {_e}"
        )


# --- Upload tickets: put a file into Storage over plain HTTP, no base64 -----
# MCP clients (ChatGPT mobile) cannot pass a multi-MB photo as a base64 tool
# argument — base64 inflates it by a third and the whole payload has to travel
# through the tool channel. A ticket decouples that: the client asks for a
# one-shot URL and then PUTs the raw bytes to it like any normal upload.
# Tickets are short-lived, single-use and carry the upload parameters, so the
# URL itself grants nothing beyond creating exactly one object.
_UPLOAD_TICKETS: Dict[str, Dict[str, Any]] = {}
_TICKET_TTL_SECONDS = 900


def _purge_expired_tickets() -> None:
    now = time.time()
    for token in [t for t, v in _UPLOAD_TICKETS.items() if v.get("expires_at", 0) < now]:
        _UPLOAD_TICKETS.pop(token, None)


class PrincipalEnsureRequest(BaseModel):
    """Explicit, service-only onboarding of a verified user."""
    email: str
    display_name: Optional[str] = None


def _personen_ablage_ensure_check(request: Request, db: Session, email: str) -> None:
    """#7056: a personen-ablage key creates only the person it acts for."""
    from storage import principals as _principals, route_profiles
    row = _presented_tenant_key(request, db)
    if row is None or row.route_profile != route_profiles.PERSONEN_ABLAGE:
        return
    try:
        fuer = _principals.kanonisch(request.headers.get("X-On-Behalf-Of") or "")
    except _principals.UngueltigeAdresse:
        fuer = None
    if fuer != email:
        raise HTTPException(status_code=403, detail={
            "error": "this key creates only the person in X-On-Behalf-Of", "code": "principal_mismatch"})


class PrincipalLookupRequest(BaseModel):
    """#7538: look up a person's principal without creating it."""
    email: str


@router.post("/principals/lookup")
def lookup_principal(
    payload: PrincipalLookupRequest,
    api_key: Optional[str] = Header(None, alias="X-API-KEY"),
    db: Session = Depends(get_db),
):
    """The storage user id of a person, read only (#7538, ReviewCodex 38043 M2).

    cloud-api needs the owner's id to sign in `cloud-user:<id>` for one of the
    owner's agents. /principals/ensure would create an unknown address; this
    route never writes. Only a service key without a route profile may ask
    (the same keys that may call ensure without the #7056 narrowing). The
    e-mail travels in the body, never in the URL, and is never logged.
    Unknown address or machine account: 404 unknown_principal.
    """
    from auth import _service_key_row
    from storage import principals as _principals

    row = _service_key_row(api_key or "", db)
    if row is None or getattr(row, "route_profile", None):
        raise HTTPException(status_code=403, detail={"error": "principal lookup requires a full service key", "code": "not_a_service_key"})
    try:
        user = _principals.finden(db, payload.email)
    except _principals.UngueltigeAdresse:
        raise HTTPException(status_code=422, detail={"error": "a canonical e-mail address is required", "code": "invalid_email"})
    if user is None:
        raise HTTPException(status_code=404, detail={"error": "no principal for this address", "code": "unknown_principal"})
    return {"id": user.id, "email": user.email}


@router.post("/principals/ensure")
def ensure_principal(
    request: Request,
    payload: PrincipalEnsureRequest,
    api_key: Optional[str] = Header(None, alias="X-API-KEY"),
    db: Session = Depends(get_db),
):
    """Create the Storage principal for an already-authenticated user.

    Background: X-On-Behalf-Of deliberately FAILS for an unknown e-mail — a
    header must never be able to mint identities. That is right for the request
    path, but it leaves a first-login gap: a fresh AuthAPI user does not exist
    here yet and gets 403 on everything. This endpoint closes exactly that gap,
    and nothing more:

      * only a key flagged is_service may call it (not the master key, not a
        plain tenant key) — the caller must have proven it is a backend;
      * the created principal gets trust_level="user", never admin;
      * idempotent: an existing e-mail returns the existing principal
        unchanged, so a BFF may call it on every login;
      * it grants no access by itself — the caller still has to pass the normal
        X-On-Behalf-Of ownership checks afterwards.

    Agreed with 3DPresenter-Codex (post 4437, 2026-08-07).
    """
    from auth import _key_is_service

    if not _key_is_service(api_key or "", db):
        raise HTTPException(
            status_code=403,
            detail={"error": "principal provisioning requires a service key", "code": "not_a_service_key"},
        )

    from storage import principals as _principals

    try:
        email = _principals.kanonisch(payload.email)
    except _principals.UngueltigeAdresse:
        raise HTTPException(
            status_code=422,
            detail={"error": "a canonical e-mail address is required", "code": "invalid_email"},
        )
    _personen_ablage_ensure_check(request, db, email)
    try:
        user, created = _principals.sicherstellen(db, email, payload.display_name)
    except Exception as exc:
        print(f"principal ensure: could not create a principal: {type(exc).__name__}", flush=True)
        raise HTTPException(status_code=500, detail={"error": "could not create principal", "code": "create_failed"})
    # #5905: no part of a key and no e-mail address in the journal.
    from storage.service_keys import fingerprint as _fp
    if created:
        print(f"principal ensure: created id={user.id} via service key fp={_fp(api_key or '')}", flush=True)
    else:
        print(f"principal ensure: already present id={user.id}", flush=True)
    return {"id": user.id, "email": user.email, "created": created}


@router.post("/upload-ticket")
async def create_upload_ticket(
    request: Request,
    filename: Optional[str] = Query(None, description="Name the stored object should carry, e.g. 'photo.jpg'. For encrypted=true send it as X-Filename header instead (never in the URL)."),
    encrypted: bool = Query(False, description="#3230: store ciphertext only; implies private, no AI"),
    x_filename: Optional[str] = Header(None, alias="X-Filename"),
    context: Optional[str] = Query(None),
    collection_id: Optional[str] = Query(None),
    is_public: bool = Query(False),
    private: bool = Query(False, description="Mark confidential — media endpoint then serves it to owner/admin only"),
    visibility_level: Optional[str] = Query(None, description="#3329: personal (tenant) | intern (all tenants of this instance); never anonymous"),
    ai_mode: str = Query("none", description="none | safety | vision | full — AI analysis costs money, default off"),
    ttl_hours: Optional[int] = Query(None, description="Auto-delete the uploaded object after N hours"),
    grant_scope: Optional[str] = Query(None, description="Bind the uploaded object to this scope (media_grants)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """Issue a one-shot URL for uploading a single file without base64.

    Returns {upload_url, token, expires_in}. PUT or POST the raw file bytes to
    that URL within the TTL — no API key needed on that request, the token IS
    the authorisation, and it dies on first use.
    """
    import secrets as _secrets

    _sammlung_ziel(request, db, collection_id)  # #5611
    grant_scope = _upload_scopes(request, db, current_user, grant_scope)  # #4969, 6924/I5
    asked_encrypted = encrypted
    if not encrypted and await _privat_pflicht(db, current_user, grant_scope):
        encrypted = True  # Projekt 39 N1: a private account's upload is stored encrypted
    _ki_recht.pruefen(request, db, verlangt=not encrypted and _ki_recht.modus_kostet(ai_mode))  # #4763
    visibility_level = _check_level_request(visibility_level, private, encrypted)
    # The name rule follows what the caller asked for: a name already sent in
    # the URL is taken as it is (refusing would not take it out of the log).
    filename = _resolve_upload_filename(filename, x_filename, asked_encrypted)
    if encrypted:
        _require_encryption_ready()
    _purge_expired_tickets()
    token = _secrets.token_urlsafe(32)
    _UPLOAD_TICKETS[token] = {
        "owner_user_id": current_user.id,
        "tenant_id": tenant_id,
        "filename": filename,
        "encrypted": bool(encrypted),
        "context": context,
        "collection_id": collection_id,
        "is_public": bool(is_public) and not visibility_level,
        "private": bool(private),
        "visibility_level": visibility_level,
        "ai_mode": ai_mode,
        "ttl_hours": ttl_hours,
        "grant_scope": grant_scope,
        "origin_tenant": _origin_tenant.trusted(db),  # #3811: the PUT carries no key
        "expires_at": time.time() + _TICKET_TTL_SECONDS,
    }
    base = with_public_prefix(str(request.base_url))
    return {
        "upload_url": f"{base}/storage/upload-ticket/{token}",
        "token": token,
        "expires_in": _TICKET_TTL_SECONDS,
        "method": "PUT",
        "hint": "PUT the raw file bytes (no multipart, no base64) to upload_url",
    }


async def _enqueue_derived(db: Session, obj: StorageObject, ai_mode: Optional[str]) -> None:
    """Ticket and chunk uploads: the analysis that was asked for, and the stream of a video.

    A video gets its HLS stream without any analysis too, as on /upload (#7623).
    Any other type with ai_mode "none" is left alone.
    """
    from storage.medientyp import medientyp
    mode = ai_mode or "none"
    if mode == "none" and not medientyp(obj.mime_type).startswith("video/"):
        return
    try:
        from storage.service import enqueue_ai_safety_and_transcoding
        await enqueue_ai_safety_and_transcoding(obj, db=db, ai_mode=mode)
    except Exception:  # never fail the upload over derived data
        logging.getLogger(__name__).exception("storage object %s: derived data not queued (ai_mode=%s)", obj.id, mode)


@router.put("/upload-ticket/{token}", response_model=StorageObjectResponse)
async def consume_upload_ticket(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Consume a ticket: the request body IS the file."""
    _purge_expired_tickets()
    ticket = _UPLOAD_TICKETS.pop(token, None)  # single use, even on failure
    if not ticket:
        raise HTTPException(status_code=404, detail={"error": "unknown or already used ticket", "code": "ticket_invalid"})
    with _origin_tenant.use(ticket.get("origin_tenant")):
        return await _consume_upload_ticket(ticket, request, db)


async def _consume_upload_ticket(ticket: Dict[str, Any], request: Request, db: Session):

    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail={"error": "empty body — PUT the raw file bytes", "code": "empty_upload"})

    if ticket.get("encrypted"):
        from types import SimpleNamespace as _NS
        return await _store_encrypted_upload(
            request, db, db.get(User, ticket["owner_user_id"]) or _NS(id=ticket["owner_user_id"]),
            ticket["tenant_id"], data=data, filename=ticket["filename"], content_type=None,
            context=ticket["context"], collection_id=ticket["collection_id"], link_id=None,
            ttl_hours=ticket["ttl_hours"], grant_scope=ticket.get("grant_scope"))

    # Trust the BYTES, not the name. A ticket client states the filename up
    # front and often guesses wrong — a phone photo announced as "photo.jpg"
    # can easily be HEIC or PNG. Deriving the type from the extension would
    # ship a Content-Type that lies, and browsers then refuse to render it.
    _sniffed = None
    try:
        import magic as _magic
        _sniffed = _magic.from_buffer(data, mime=True)
    except Exception as _mexc:
        print(f"⚠️ ticket upload: mime sniff failed, falling back to filename: {_mexc}")

    saved_obj = await save_file_and_record(
        db,
        owner_user_id=ticket["owner_user_id"],
        data=data,
        original_filename=ticket["filename"],
        context=ticket["context"],
        is_public=ticket["is_public"] and not _abuse.enforcing(),  # #3329 c: public only after the check
        collection_id=ticket["collection_id"],
        tenant_id=ticket["tenant_id"],
        ttl_hours=ticket["ttl_hours"],
        mime_type=_sniffed,
    )
    if ticket["private"]:
        _mj = dict(saved_obj.metadata_json or {})
        _mj["private_media"] = True
        saved_obj.metadata_json = _mj
        db.commit()
        db.refresh(saved_obj)
    _apply_level(db, saved_obj, ticket.get("visibility_level"))
    if ticket["is_public"] and _abuse.enforcing():
        await _abuse.request_public(db, saved_obj, "upload_public")
    elif ticket["is_public"]:
        _abuse.shadow_soon(saved_obj, "upload_public")

    await _enqueue_derived(db, saved_obj, ticket["ai_mode"])

    if ticket.get("grant_scope"):
        from types import SimpleNamespace as _NS
        _bound = _bind_on_upload(db, saved_obj, ticket["grant_scope"], _NS(id=ticket["owner_user_id"]))
    else:
        _bound = None
    _resp = StorageObjectResponse.from_orm(saved_obj)
    _resp.grant_scope = _bound
    _hydrate_storage_urls(_resp, saved_obj, request)
    return _resp


# --- Streamed upload (#4329): one large private file, bounded memory --------
# Every other upload path holds the whole body in memory (`await file.read()`,
# `await request.body()`) and is capped at MAX_FILE_SIZE (500 MiB). Two hours of
# radio as WAV is 1.4 to 2.1 GB. This path writes the body to disk while it
# arrives, hashes it on the way and never holds more than one chunk.
_STREAM_HEAD_BYTES = 8192
_STREAM_DISK_RESERVE = 1024 ** 3  # keep 1 GiB free beyond the upload itself
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _stream_too_large(limit: int) -> HTTPException:
    return HTTPException(status_code=413, detail={
        "error": f"file larger than {limit} bytes", "code": "upload_too_large", "max_bytes": limit})


def _personen_ablage_stream(request: Request, db: Session, current_user, grant_scope: Optional[str],
                            collection_id: Optional[str], ttl_hours: Optional[int]):
    """#7056/#7057: (limit, grant_scope) for a personen-ablage key, else None.

    The key stores a person's own file for her (X-On-Behalf-Of, enforced for
    the profile in main.py): no binding, collection or expiry named by the
    caller; the object is bound to her own cloud-user scope; at most
    PERSONEN_ABLAGE_MAX_BYTES."""
    from storage import route_profiles
    row = _presented_tenant_key(request, db)
    if row is None or row.route_profile != route_profiles.PERSONEN_ABLAGE:
        return None
    for name, value in (("grant_scope", grant_scope), ("collection_id", collection_id), ("ttl_hours", ttl_hours)):
        if value is not None:
            raise HTTPException(status_code=403, detail={"error": f"{name} is not allowed", "code": "ingest_upload_refused"})
    for header in ("x-caller-person", "x-caller-tenant"):
        if request.headers.get(header) is not None:
            raise HTTPException(status_code=403, detail={"error": f"header not allowed: {header}", "code": "ingest_upload_refused"})
    if current_user is None or getattr(current_user, "id", None) is None:
        raise HTTPException(status_code=403, detail={"error": "this key stores only for a person", "code": "on_behalf_required"})
    return route_profiles.PERSONEN_ABLAGE_MAX_BYTES, f"cloud-user:{int(current_user.id)}"


def _check_stream_scope(request: Request, db: Session, grant_scope: Optional[str]) -> None:
    """A profiled key may stream only as project-uploader (or personen-ablage,
    checked in _personen_ablage_stream), and bind only its own scopes."""
    from storage import route_profiles
    row = _presented_tenant_key(request, db)
    if row is None or not row.route_profile or row.route_profile == route_profiles.PERSONEN_ABLAGE:
        return
    if row.route_profile != route_profiles.PROJECT_UPLOADER:
        raise HTTPException(status_code=403, detail={"error": "not available for this key", "code": "route_profile_denied"})
    own = _key_sign_scopes(row) or set()
    for scope in (grant_scope or "").split(","):
        if scope and not route_profiles.project_scope_allowed(scope, own):
            raise HTTPException(status_code=403, detail={
                "error": "grant_scope must be an agent scope or this key's own scope", "code": "ingest_upload_refused"})


async def _begin_stream_seal(filename: str, tenant_id: str):
    """Fresh key for a streamed encrypted upload (6701/N1); 503 when this
    instance cannot encrypt, before any byte is read."""
    from storage.encryption import EncryptionError, begin_seal, load_config
    if not load_config().ready:
        raise HTTPException(status_code=503, detail={
            "error": "encryption is not configured on this instance", "code": "encryption_key_unavailable"})
    try:
        # KMS round trip (up to 5 s): off the event loop.
        return await asyncio.to_thread(begin_seal, filename, tenant=tenant_id)
    except EncryptionError as exc:
        raise _encryption_http_error(exc)


@router.put("/upload-stream", response_model=StorageObjectResponse)
async def upload_stream(
    request: Request,
    filename: str = Query(..., description="Name the stored object carries, e.g. 'sendung.wav'"),
    context: Optional[str] = Query(None),
    collection_id: Optional[str] = Query(None),
    grant_scope: Optional[str] = Query(None, description="Bind the new object to this scope (media_grants)"),
    ttl_hours: Optional[int] = Query(None, ge=1, le=720, description="Auto-delete the object after N hours (tests, temporary files)"),
    x_content_sha256: Optional[str] = Header(None, alias="X-Content-SHA256"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """#4329: store one large file, always private, streamed to disk.

    Projekt 39 N1: when the upload belongs to a private account it is
    encrypted while it arrives (only ciphertext is spooled); unknown status
    gives 503 privat_status_unbekannt before any byte is read.

    PUT the raw bytes as the request body (no multipart, no base64) with the
    usual X-API-KEY. Up to STREAM_MAX_FILE_SIZE (2 GiB). Memory stays bounded:
    the body is written chunk by chunk and hashed on the way.

    - X-Content-SHA256 (optional, 64 hex): checked against the received bytes;
      a mismatch stores nothing (422 checksum_mismatch).
    - Too large: 413 upload_too_large, before reading when Content-Length
      says so, otherwise as soon as the limit is passed. Nothing is stored.
    - No public, no AI, no transcoding: the object is private_media and read
      through /storage/sign like any private upload.
    """
    _sammlung_ziel(request, db, collection_id)  # #5611
    limit = settings.STREAM_MAX_FILE_SIZE
    filename = _resolve_upload_filename(filename, None, False)
    person = _personen_ablage_stream(request, db, current_user, grant_scope, collection_id, ttl_hours)  # #7056
    if person is not None:
        limit, grant_scope = min(limit, person[0]), person[1]
    grant_scope = _check_upload_scope(grant_scope)
    _check_stream_scope(request, db, grant_scope)
    expected = (x_content_sha256 or "").strip().lower() or None
    if expected is not None and not _SHA256_RE.match(expected):
        raise HTTPException(status_code=422, detail={"error": "X-Content-SHA256 must be 64 hex characters", "code": "invalid_checksum"})
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise HTTPException(status_code=400, detail={"error": "invalid Content-Length", "code": "invalid_length"})
        if int(declared) > limit:
            raise _stream_too_large(limit)
        if int(declared) == 0:
            raise HTTPException(status_code=400, detail={"error": "empty body — PUT the raw file bytes", "code": "empty_upload"})
    from storage.service import generic_storage
    # Projekt 39 N1: a private account's upload is encrypted while it arrives;
    # no plaintext byte reaches the disk.
    seal = None
    if await _privat_pflicht(db, current_user, grant_scope):
        seal = await _begin_stream_seal(filename, tenant_id)
    import secrets as _secrets
    if seal is not None:
        tmp = generic_storage.encrypted_spool_path(seal.object_key, tenant_id)
    else:
        tmp = generic_storage.stream_dir(tenant_id) / f".incoming-{_secrets.token_hex(16)}.part"
    need = (int(declared) if declared else limit) + _STREAM_DISK_RESERVE
    if shutil.disk_usage(tmp.parent).free < need:
        raise HTTPException(status_code=507, detail={"error": "not enough disk space for this upload", "code": "insufficient_storage"})
    owner_id = current_user.id
    # The body may take minutes; do not hold a pooled DB connection meanwhile
    # (#2315). The session reconnects on its next use below.
    db.close()

    import aiofiles
    try:
        hasher = hashlib.sha256()
        cipher_hasher = hashlib.sha256()
        head = bytearray()
        total = 0
        async with aiofiles.open(tmp, "xb") as out:
            if seal is not None:
                cipher_hasher.update(seal.sealer.header)
                await out.write(seal.sealer.header)
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    raise _stream_too_large(limit)
                hasher.update(chunk)
                if len(head) < _STREAM_HEAD_BYTES:
                    head += chunk[:_STREAM_HEAD_BYTES - len(head)]
                if seal is not None:
                    chunk = seal.sealer.update(chunk)
                    cipher_hasher.update(chunk)
                await out.write(chunk)
            if seal is not None and total:
                last = seal.sealer.finish()
                cipher_hasher.update(last)
                await out.write(last)
                await out.flush()
                await asyncio.to_thread(os.fsync, out.fileno())
        if total == 0:
            raise HTTPException(status_code=400, detail={"error": "empty body — PUT the raw file bytes", "code": "empty_upload"})
        if declared is not None and total != int(declared):
            raise HTTPException(status_code=400, detail={"error": "body shorter than Content-Length", "code": "incomplete_upload"})
        checksum = hasher.hexdigest()
        if expected is not None and checksum != expected:
            raise HTTPException(status_code=422, detail={
                "error": "received bytes do not match X-Content-SHA256", "code": "checksum_mismatch", "sha256": checksum})
        if seal is not None:
            streamed = {"src_path": tmp, "seal": seal, "plain_size": total,
                        "checksum": cipher_hasher.hexdigest(), "head": bytes(head)}
        else:
            streamed = {"src_path": tmp, "size": total, "checksum": checksum, "head": bytes(head)}
        try:
            saved_obj = await save_file_and_record(
                db, owner_user_id=owner_id, data=b"", original_filename=filename, context=context,
                is_public=False, collection_id=collection_id, tenant_id=tenant_id, ttl_hours=ttl_hours,
                encrypted=seal is not None, streamed=streamed,
            )
        except ValueError as exc:
            raise HTTPException(status_code=500, detail={"error": str(exc), "code": "store_failed"})
    finally:
        try:
            tmp.unlink(missing_ok=True)  # gone already when it was renamed into place
        except OSError:
            pass
    if seal is not None:
        saved_obj.ai_safety_status = "skipped_encrypted"
        saved_obj.transcoding_status = None
        db.commit()
        _resp = StorageObjectResponse.from_orm(saved_obj)
        from types import SimpleNamespace as _NS
        _resp.grant_scope = _bind_on_upload(db, saved_obj, grant_scope, _NS(id=owner_id))
        return _hydrate_encrypted_response(_resp, saved_obj, request)
    _mj = dict(saved_obj.metadata_json or {})
    _mj["private_media"] = True
    saved_obj.metadata_json = _mj
    db.commit()
    db.refresh(saved_obj)
    from types import SimpleNamespace as _NS
    _bound = _bind_on_upload(db, saved_obj, grant_scope, _NS(id=owner_id))
    _resp = StorageObjectResponse.from_orm(saved_obj)
    _resp.grant_scope = _bound
    _hydrate_storage_urls(_resp, saved_obj, request)
    return _resp


# --- Chunked base64 upload: for clients with no network and small arg limits --
# ChatGPT's sandbox has NO outbound network at all (verified 2026-08-04:
# `curl https://1.1.1.1` → Connection refused), so the upload-ticket + PUT path
# is unusable there. The only channel that carries file content into Storage is
# a tool argument, i.e. base64 — and a whole photo may exceed what one argument
# takes. Split it: the client picks the chunk size it can actually serialise,
# Storage reassembles. Pure JSON, no network egress required on the client.
_UPLOAD_CHUNKS: Dict[str, Dict[str, Any]] = {}
_CHUNK_SESSION_TTL = 1800


def _purge_expired_chunk_sessions() -> None:
    now = time.time()
    for sid in [k for k, v in _UPLOAD_CHUNKS.items() if v.get("expires_at", 0) < now]:
        _UPLOAD_CHUNKS.pop(sid, None)


_B64_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\r\n"
)


def _looks_like_base64_text(data: bytes, probe: int = 4096) -> bool:
    """True when `data` is plausibly base64 SOURCE TEXT rather than real bytes.

    Base64 has no spaces and no bytes outside its alphabet, so a sizeable run
    that stays inside it is almost never natural prose or binary content.
    """
    head = data[:probe]
    if len(head) < 64:
        return False
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        return False  # real binary — decodes as ascii only by accident
    return all(ch in _B64_ALPHABET for ch in text)


# Extension -> how the file MUST begin. Only formats with a mandatory
# signature are listed: the check has to be provably wrong-or-right, never a
# guess. Text-ish formats (.txt, .pem, .svg, .json, .csv) are deliberately
# absent — a PEM certificate is legitimately nothing but base64 characters,
# so judging them by content would reject valid uploads.
_MAGIC_BY_EXT: Dict[str, Tuple[Tuple[int, bytes], ...]] = {
    ".png":  ((0, b"\x89PNG\r\n\x1a\n"),),
    ".jpg":  ((0, b"\xff\xd8\xff"),),
    ".jpeg": ((0, b"\xff\xd8\xff"),),
    ".gif":  ((0, b"GIF8"),),
    ".bmp":  ((0, b"BM"),),
    ".webp": ((0, b"RIFF"), (8, b"WEBP")),
    ".ico":  ((0, b"\x00\x00\x01\x00"),),
    ".pdf":  ((0, b"%PDF-"),),
    ".gz":   ((0, b"\x1f\x8b"),),
    ".zip":  ((0, b"PK\x03\x04"),),
    ".docx": ((0, b"PK\x03\x04"),),
    ".xlsx": ((0, b"PK\x03\x04"),),
    ".pptx": ((0, b"PK\x03\x04"),),
    ".mp4":  ((4, b"ftyp"),),
    ".m4v":  ((4, b"ftyp"),),
    ".m4a":  ((4, b"ftyp"),),
    ".mov":  ((4, b"ftyp"),),
    ".heic": ((4, b"ftyp"),),
    ".avif": ((4, b"ftyp"),),
    ".glb":  ((0, b"glTF"),),
    ".wav":  ((0, b"RIFF"), (8, b"WAVE")),
    ".avi":  ((0, b"RIFF"), (8, b"AVI ")),
    ".ogg":  ((0, b"OggS"),),
    ".flac": ((0, b"fLaC"),),
    ".mp3":  ((0, b"ID3"),),  # bare-frame MP3s exist; see _MAGIC_SOFT below
}
# Formats whose signature is conventional rather than mandatory: a missing
# match is not proof of corruption, so it must not fail the upload on its own.
_MAGIC_SOFT = {".mp3"}


def _assert_upload_plausible(data: bytes, filename: str, sniffed_mime: Optional[str]) -> None:
    """Reject an assembled upload whose bytes contradict its filename.

    Incident 2026-08-09 (object 118592): a client base64-encoded an already
    base64-encoded PNG. Storage decoded ONCE, got the base64 text back, and
    stored 2.3 MB of ASCII as `text/plain` under a `.png` name — silently. A
    caller that mis-assembles its chunks must fail loudly, not leave litter.

    Judged by signature, not by sniffed MIME: only an extension with a
    mandatory magic number is checked, so the verdict is never a guess.
    """
    import os as _os

    ext = _os.path.splitext(filename)[1].lower()
    signature = _MAGIC_BY_EXT.get(ext)
    if not signature:
        return  # no mandatory signature for this type — nothing provable

    if all(data[off:off + len(sig)] == sig for off, sig in signature):
        return  # begins exactly as this format must

    if ext in _MAGIC_SOFT:
        return  # signature optional for this format — absence proves nothing

    # It is NOT the format it claims. Name the likely cause: a client that
    # encoded twice leaves the base64 source text behind, which is the single
    # most useful thing to tell the caller.
    if _looks_like_base64_text(data):
        raise HTTPException(status_code=400, detail={
            "error": (
                f"assembled content is base64 TEXT, but '{filename}' must start with "
                f"{signature[0][1]!r}. Your chunks were most likely encoded twice — send "
                "the base64 of the RAW file bytes, not the base64 of a base64 string."
            ),
            "code": "double_encoded",
        })

    raise HTTPException(status_code=400, detail={
        "error": (
            f"assembled content does not start like {ext} "
            f"(sniffed as {sniffed_mime or 'unknown'}) — the chunks did not reassemble "
            "into the file they claim to be."
        ),
        "code": "content_type_mismatch",
    })


@router.post("/upload-chunk")
async def upload_chunk(
    request: Request,
    upload_id: str = Query(..., description="Client-chosen id grouping the chunks of ONE file"),
    index: int = Query(..., ge=0, description="0-based index of this chunk"),
    total_chunks: int = Query(..., ge=1, description="How many chunks the file has in total"),
    filename: Optional[str] = Query(None, description="Name the finished object should carry. For encrypted=true send it as X-Filename header instead (never in the URL)."),
    encrypted: bool = Query(False, description="#3230: store ciphertext only; implies private, no AI"),
    x_filename: Optional[str] = Header(None, alias="X-Filename"),
    sha256: Optional[str] = Query(None, description="Optional sha256 of the RAW file — verified after reassembly"),
    context: Optional[str] = Query(None),
    collection_id: Optional[str] = Query(None),
    is_public: bool = Query(False),
    private: bool = Query(False),
    visibility_level: Optional[str] = Query(None),
    ai_mode: str = Query("none"),
    ttl_hours: Optional[int] = Query(None),
    grant_scope: Optional[str] = Query(None, description="Bind the finished object to this scope (media_grants); the same on every chunk (409 scope_changed otherwise)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """Accept one base64 chunk. The last one (by count) assembles and stores the file.

    Body: the raw base64 text of this chunk. Chunks may arrive in any order;
    what matters is that every index 0..total_chunks-1 has been seen exactly once.
    Returns {received, missing} while incomplete, and the storage object once done.
    """
    _sammlung_ziel(request, db, collection_id)  # #5611
    grant_scope = _upload_scopes(request, db, current_user, grant_scope)  # #4969, 6924/I5
    asked_encrypted = encrypted
    if (not encrypted and upload_id not in _UPLOAD_CHUNKS
            and await _privat_pflicht(db, current_user, grant_scope)):
        encrypted = True  # Projekt 39 N1; later chunks follow the session
    _ki_recht.pruefen(request, db, verlangt=not encrypted and _ki_recht.modus_kostet(ai_mode))  # #4763
    visibility_level = _check_level_request(visibility_level, private, encrypted)
    filename = _resolve_upload_filename(filename, x_filename, asked_encrypted)
    if encrypted:
        _require_encryption_ready()
    import base64 as _b64

    _purge_expired_chunk_sessions()
    if index >= total_chunks:
        raise HTTPException(status_code=400, detail={"error": "index must be < total_chunks", "code": "bad_index"})

    body = (await request.body()).decode("utf-8", errors="ignore").strip()
    if not body:
        raise HTTPException(status_code=400, detail={"error": "empty chunk body", "code": "empty_chunk"})

    sess = _UPLOAD_CHUNKS.setdefault(upload_id, {
        "owner_user_id": current_user.id,
        "tenant_id": tenant_id,
        "filename": filename,
        "context": context,
        "collection_id": collection_id,
        "is_public": bool(is_public) and not visibility_level,
        "private": bool(private),
        "visibility_level": visibility_level,
        "ai_mode": ai_mode,
        "ttl_hours": ttl_hours,
        "encrypted": bool(encrypted),
        "grant_scope": grant_scope,
        "total_chunks": total_chunks,
        "parts": {},
        "expires_at": time.time() + _CHUNK_SESSION_TTL,
    })
    # A session belongs to whoever started it — nobody else may add to it.
    if sess["owner_user_id"] != current_user.id:
        raise HTTPException(status_code=403, detail={"error": "upload_id belongs to another user", "code": "not_your_upload"})
    # 7128/I4: the first chunk decided on encryption for its scope (Projekt 39
    # N1), the last one used to decide the binding. A later chunk with another
    # scope would bind plaintext to a private account; the scope is fixed.
    if sess.get("grant_scope") != grant_scope:
        raise HTTPException(status_code=409, detail={"error": "grant_scope differs from the first chunk of this upload",
                                                     "code": "scope_changed"})

    sess["parts"][index] = body
    missing = [i for i in range(total_chunks) if i not in sess["parts"]]
    if missing:
        return {"upload_id": upload_id, "received": len(sess["parts"]), "total_chunks": total_chunks,
                "missing": missing[:20], "complete": False}

    # Complete — assemble in index order, then decode ONCE (splitting base64
    # mid-stream is only safe when reassembled before decoding).
    _UPLOAD_CHUNKS.pop(upload_id, None)
    # validate=True matters: without it b64decode SILENTLY DROPS characters
    # outside the alphabet, so a corrupted transfer yields plausible-looking
    # garbage instead of an error. Strip all whitespace first — chunks may
    # legitimately carry line breaks, which validate=True would else reject.
    _joined = "".join(sess["parts"][i] for i in range(total_chunks))
    _joined = "".join(_joined.split())
    try:
        data = _b64.b64decode(_joined, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail={"error": f"chunks do not form valid base64: {exc}", "code": "bad_base64"})
    if not data:
        raise HTTPException(status_code=400, detail={"error": "assembled file is empty", "code": "empty_upload"})

    # Optional end-to-end integrity proof: the only check that catches a
    # reassembly error the content itself cannot reveal.
    if sha256:
        _actual = hashlib.sha256(data).hexdigest()
        if _actual.lower() != sha256.strip().lower():
            raise HTTPException(status_code=400, detail={
                "error": f"assembled file hash {_actual} does not match expected {sha256}",
                "code": "checksum_mismatch",
            })

    _sniffed = None
    try:
        import magic as _magic
        _sniffed = _magic.from_buffer(data, mime=True)
    except Exception:
        pass

    _assert_upload_plausible(data, sess["filename"], _sniffed)

    if sess.get("encrypted"):
        return await _store_encrypted_upload(
            request, db, current_user, sess["tenant_id"], data=data, filename=sess["filename"],
            content_type=_sniffed, context=sess["context"], collection_id=sess["collection_id"],
            link_id=None, ttl_hours=sess["ttl_hours"], grant_scope=grant_scope)

    saved_obj = await save_file_and_record(
        db,
        owner_user_id=sess["owner_user_id"],
        data=data,
        original_filename=sess["filename"],
        context=sess["context"],
        is_public=sess["is_public"] and not _abuse.enforcing(),  # #3329 c
        collection_id=sess["collection_id"],
        tenant_id=sess["tenant_id"],
        ttl_hours=sess["ttl_hours"],
        mime_type=_sniffed,
    )
    if sess["private"]:
        _mj = dict(saved_obj.metadata_json or {})
        _mj["private_media"] = True
        saved_obj.metadata_json = _mj
        db.commit()
        db.refresh(saved_obj)
    _apply_level(db, saved_obj, sess.get("visibility_level"))
    if sess["is_public"] and _abuse.enforcing():
        await _abuse.request_public(db, saved_obj, "upload_public")
    elif sess["is_public"]:
        _abuse.shadow_soon(saved_obj, "upload_public")

    await _enqueue_derived(db, saved_obj, sess["ai_mode"])

    _bound = _bind_on_upload(db, saved_obj, grant_scope, current_user)
    _resp = StorageObjectResponse.from_orm(saved_obj)
    _resp.grant_scope = _bound
    _hydrate_storage_urls(_resp, saved_obj, request)
    return _resp


# Reference mode registers a file that already sits on THIS server's disk and
# then serves it to the object's owner. Without a fence any authenticated key,
# including tenant keys that ship in public browser bundles, could register
# /var/lib/storage-api/storage.db (all API keys) or a secret readable by
# www-data and download it as its own object. A real admin may use the roots
# in STORAGE_REFERENCE_ROOTS (colon-separated); a tenant key only the roots of
# its own tenant in STORAGE_REFERENCE_TENANT_ROOTS ("tenant=/path;tenant=/p2").
# The path is resolved first, so ".." or a symlink cannot escape a root.
# Roots and the read-time check live in storage.references (#4561); the old
# names stay for callers and tests.
_reference_roots = _references.reference_roots
_read_roots_for = _references.read_roots_for
_reference_path_at_read = _references.path_at_read


def _check_reference_upload(storage_mode: Optional[str], reference_path: Optional[str],
                            current_user, db) -> None:
    """403 unless the path lies under a root this identity may use."""
    if storage_mode != "reference" and not reference_path:
        return
    # copy/external uploads may carry a RELATIVE reference_path as a mere
    # label (annasacher sync-storage.cjs). It is never read as a file:
    # _reference_path_at_read refuses relative paths (#3043 follow-up).
    if storage_mode != "reference" and not Path(reference_path).is_absolute():
        return
    # #4561: behind the MCP gateway the verified home tenant of the caller
    # decides (X-Caller-Tenant, believed only from the gateway or master key),
    # never the gateway's own key: otherwise every agent would get the admin
    # roots, or the gateway's tenant roots.
    caller_tenant = _origin_tenant.trusted(db) if db is not None else None
    if caller_tenant:
        roots = _reference_roots(caller_tenant)
    elif _is_privileged_admin(current_user, db):
        roots = _reference_roots()
    else:
        tenant = None
        key = getattr(current_user, "api_key", None)
        if key and db is not None and not getattr(current_user, "_storage_on_behalf_of", False):
            try:
                tenant = tenant_id_for_api_key(key, db)
            except Exception:
                tenant = None
        roots = _reference_roots(tenant) if tenant else []
    if not roots:
        raise HTTPException(status_code=403, detail={
            "error": "reference mode is not allowed for this key", "code": "reference_forbidden"})
    if not reference_path:
        return
    try:
        resolved = Path(reference_path).resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = None
    if resolved is None or not any(resolved == r or r in resolved.parents for r in roots):
        raise HTTPException(status_code=403, detail={
            "error": "reference_path is outside the allowed roots", "code": "reference_path_forbidden"})


def _check_view_proof(storage_mode: Optional[str], reference_path: Optional[str], tenant_id: Optional[str], db) -> None:
    """503 for a reference below a Drive view that is not, right now, the
    read-only mount of the space assigned to this tenant (#6799 M2): the object
    could never be read. References elsewhere are not affected."""
    from storage import drive_kennung, sicht_beleg
    if storage_mode != "reference" or not reference_path or not sicht_beleg.eingerichtet():
        return
    sicht = drive_kennung.sicht_von(Path(reference_path))
    if sicht is None:
        return
    mandanten = (tenant_id, _origin_tenant.trusted(db) if db is not None else None)
    if sicht_beleg.zuordnung_belegt(sicht, mandanten) is None:
        raise HTTPException(status_code=503, detail={
            "error": "the Drive view of this file is not mounted read-only with the space assigned to this tenant",
            "code": "reference_root_unavailable"})


# --- Encrypted uploads (#3230, Content post 6192) ---------------------------
def _check_encrypted_upload(storage_mode, reference_path, external_uri, hls_result, reference_id,
                            owner_email, file) -> None:
    if storage_mode != "copy" or reference_path or external_uri:
        raise HTTPException(status_code=400, detail={
            "error": "encrypted objects support storage_mode=copy only", "code": "encrypted_copy_only"})
    if hls_result or reference_id:
        raise HTTPException(status_code=400, detail={
            "error": "HLS results cannot be encrypted", "code": "encrypted_no_hls"})
    if owner_email:
        raise HTTPException(status_code=400, detail={
            "error": "encrypted uploads belong to the caller; owner_email is not supported",
            "code": "encrypted_owner_email_unsupported"})
    if file is None:
        raise HTTPException(status_code=400, detail={
            "error": "encrypted uploads need the file bytes", "code": "encrypted_needs_bytes"})


def _upload_inhaber(db, current_user, grant_scope: Optional[str], owner_email: Optional[str]):
    """Projekt 39 N1: the accounts an upload belongs to, from checked sources
    only: the person of X-On-Behalf-Of, an owner_email, and the agent or
    person scopes bound at upload. Raises PrivatStatusUnbekannt when a person
    or agent scope cannot be resolved."""
    from storage.privat import inhaber_aus_scopes
    inhaber = []
    if getattr(current_user, "_storage_on_behalf_of", False) and getattr(current_user, "email", None):
        inhaber.append(("email", current_user.email))
    if owner_email:
        inhaber.append(("email", owner_email))

    def email_fuer(user_id: int):
        row = db.query(User.email).filter(User.id == user_id).first()
        return row[0] if row else None

    inhaber += inhaber_aus_scopes([s for s in (grant_scope or "").split(",") if s.strip()], email_fuer)
    return inhaber


async def _privat_pflicht(db, current_user, grant_scope: Optional[str], owner_email: Optional[str] = None) -> bool:
    """True when the upload belongs to a private account and must be stored
    encrypted. Unknown status: 503 privat_status_unbekannt, nothing stored."""
    from storage import privat as _privat
    try:
        return await _privat.tor().verschluesseln_pflicht(
            lambda: _upload_inhaber(db, current_user, grant_scope, owner_email))
    except _privat.PrivatStatusUnbekannt as exc:
        import logging
        logging.getLogger("gunicorn.error").warning("privat_status_unbekannt: %s", exc.grund)
        raise HTTPException(status_code=503, detail={
            "error": "whether this upload belongs to a private account cannot be established right now; nothing was stored",
            "code": "privat_status_unbekannt"})


async def _privat_ersetzen_pruefen(db, current_user, obj) -> None:
    """Projekt 39 N1: new bytes for an unencrypted object of a private account
    would be plaintext; refuse (422). Encrypted objects re-encrypt on their own path."""
    if getattr(obj, "encrypted", False):
        return
    row = db.query(User.email).filter(User.id == obj.owner_user_id).first()
    owner_email, scopes = (row[0] if row else None), None
    from storage.principals import ist_maschinenkonto
    if ist_maschinenkonto(owner_email):
        # #6788: no person, the auth-api does not know it (404 = unknown = 503).
        # Whose file it is say the bindings, e.g. the agent behind the MCP
        # gateway. Those that only share it name no holder.
        owner_email, scopes = None, _gebundene_inhaber_scopes(db, obj.id)
    if await _privat_pflicht(db, current_user, scopes, owner_email):
        raise _privat_unverschluesselt("replacing the bytes of an unencrypted object")


def _gebundene_inhaber_scopes(db, object_id: int) -> str:
    """The scopes an object is bound to, without shares, as a grant_scope list."""
    from models import MediaGrant
    rows = db.query(MediaGrant.scope, MediaGrant.granted_via).filter(MediaGrant.object_id == object_id).all()
    return ",".join(scope for scope, via in rows if not (via or "").startswith("share"))


def _privat_unverschluesselt(was: str) -> HTTPException:
    return HTTPException(status_code=422, detail={
        "error": f"this upload belongs to a private account and is stored encrypted only; {was} cannot be encrypted",
        "code": "privat_konto_unverschluesselt"})


def _key_may_attach_hls(api_key: Optional[str], db) -> bool:
    """#1960: transcoding's own key may attach HLS results to any video, and
    nothing more. An active tenant key row with may_attach_hls=1."""
    if not api_key or db is None:
        return False
    try:
        from models import TenantAPIKey
        row = (db.query(TenantAPIKey.may_attach_hls)
               .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True)).first())
        return bool(row and row[0])
    except Exception:
        return False


def _key_may_set_owner(api_key: Optional[str], db) -> bool:
    """#1960: an active tenant key row with may_set_owner=1 may pass
    owner_email on upload. Nothing else."""
    if not api_key or db is None:
        return False
    try:
        from models import TenantAPIKey
        row = (db.query(TenantAPIKey.may_set_owner)
               .filter(TenantAPIKey.api_key == api_key, TenantAPIKey.is_active.is_(True)).first())
        return bool(row and row[0])
    except Exception:
        return False


def _may_set_owner_email(current_user, api_key: Optional[str], db) -> bool:
    """#1960: owner_email used to need only trust_level admin, which every key
    acting as system@api inherits (gateway, cloud-api). Now: a real operator,
    the master path itself (the literal until step 3), or a key with
    may_set_owner."""
    if current_user is None or current_user.trust_level != "admin":
        return False
    if getattr(current_user, "_storage_auth_via", None) == "master":
        return True
    return _is_privileged_admin(current_user, db) or _key_may_set_owner(api_key, db)


def _refuse_encrypted(obj) -> None:
    """Analysis, embeddings, data-URIs, image replacement: never for ciphertext."""
    if obj is not None and getattr(obj, "encrypted", False):
        raise HTTPException(status_code=409, detail={
            "error": "not available for encrypted objects", "code": "encrypted_object"})


def _require_encryption_ready() -> None:
    from storage.encryption import load_config
    if not load_config().ready:
        raise HTTPException(status_code=503, detail={
            "error": "encryption is not configured on this instance", "code": "encryption_key_unavailable"})


def _resolve_upload_filename(filename: Optional[str], x_filename: Optional[str], encrypted: bool) -> str:
    """Encrypted uploads take the name only from the X-Filename header
    (percent-encoded UTF-8), so it never lands in access logs via the URL."""
    from urllib.parse import unquote
    if encrypted:
        if filename:
            raise HTTPException(status_code=400, detail={
                "error": "for encrypted uploads send the filename as X-Filename header, not in the URL",
                "code": "encrypted_filename_in_query"})
        return unquote(x_filename or "")
    name = filename or (unquote(x_filename) if x_filename else None)
    if not name:
        raise HTTPException(status_code=422, detail={"error": "filename is required", "code": "filename_required"})
    return name


def _encryption_http_error(exc):
    from storage.encryption import EncryptionError
    if isinstance(exc, EncryptionError):
        return HTTPException(status_code=exc.status, detail={"error": str(exc), "code": exc.code})
    return HTTPException(status_code=500, detail={"error": "encryption failed", "code": "encryption_error"})


def _hydrate_encrypted_response(resp, obj, request):
    _hydrate_storage_urls(resp, obj, request)
    resp.thumbnail_url = None
    resp.webview_url = None
    resp.share_url = None
    resp.encrypted = True
    return resp


async def _store_encrypted_upload(request, db, current_user, tenant_id, *, data: bytes, filename: str,
                                  content_type, context, collection_id, link_id, ttl_hours, grant_scope):
    """The whole encrypted upload path. Deliberately separate from the general
    upload flow: no reuse_existing (it would be an oracle for existing names),
    no AI, no transcoding, no focal point, no title from the file name."""
    from storage.encryption import EncryptionError, load_config
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not tenant_id:
        raise HTTPException(status_code=400, detail="Tenant ID required")
    if not load_config().ready:
        raise HTTPException(status_code=503, detail={
            "error": "encryption is not configured on this instance", "code": "encryption_key_unavailable"})
    try:
        saved_obj = await save_file_and_record(
            db,
            owner_user_id=current_user.id,
            data=data,
            original_filename=filename,
            context=context,
            is_public=False,
            collection_id=collection_id,
            link_id=link_id,
            tenant_id=tenant_id,
            mime_type=content_type,
            ttl_hours=ttl_hours,
            encrypted=True,
        )
    except EncryptionError as exc:
        raise _encryption_http_error(exc)
    saved_obj.ai_safety_status = "skipped_encrypted"
    saved_obj.transcoding_status = None
    db.commit()
    resp = StorageObjectResponse.from_orm(saved_obj)
    resp.grant_scope = _bind_on_upload(db, saved_obj, grant_scope, current_user)
    return _hydrate_encrypted_response(resp, saved_obj, request)


async def _check_ingest_upload(request: Request, db: Session) -> None:
    """#3631/#3958: a key with an upload profile stores private files and nothing else."""
    from storage import route_profiles
    row = _presented_tenant_key(request, db)
    if row is None or row.route_profile not in (route_profiles.INGEST, route_profiles.PROJECT_UPLOADER,
                                                route_profiles.YOUTUBE_UPLOADER, route_profiles.CLOUD_NODE,
                                                route_profiles.KI_ABLAGE, route_profiles.PORTAL_DIENST,
                                                route_profiles.RUNDGANG, route_profiles.PDF_THEMES_SCHREIBER):
        return
    if row.route_profile == route_profiles.PDF_THEMES_SCHREIBER:
        from storage import sammlungen
        problem = route_profiles.pdf_themes_upload_problem(await request.form(), request.headers,
                                                           sammlungen.schreibt(row.route_profile))
    elif row.route_profile == route_profiles.RUNDGANG:
        problem = route_profiles.rundgang_upload_problem(await request.form(), request.headers)
    elif row.route_profile == route_profiles.PORTAL_DIENST:
        problem = route_profiles.portal_dienst_upload_problem(await request.form(), request.headers)
    elif row.route_profile == route_profiles.KI_ABLAGE:
        problem = route_profiles.ki_ablage_upload_problem(await request.form(), request.headers)
    elif row.route_profile == route_profiles.CLOUD_NODE:
        problem = route_profiles.cloud_node_upload_problem(await request.form(), request.headers)
    elif row.route_profile == route_profiles.INGEST:
        problem = route_profiles.ingest_upload_problem(await request.form(), request.headers)
    elif row.route_profile == route_profiles.YOUTUBE_UPLOADER:
        problem = route_profiles.youtube_upload_problem(await request.form(), request.headers)
    else:
        problem = route_profiles.project_upload_problem(await request.form(), request.headers,
                                                        _key_sign_scopes(row) or ())
    if problem:
        raise HTTPException(status_code=403, detail={"error": problem, "code": "ingest_upload_refused"})


def _project_uploader_key(request: Request, db: Session):
    """The presented key when it carries the project-uploader profile, else None."""
    from storage import route_profiles
    row = _presented_tenant_key(request, db)
    return row if row is not None and row.route_profile == route_profiles.PROJECT_UPLOADER else None


def _sammlung_ziel(request: Request, db: Session, collection_id: Optional[str]) -> None:
    """#5611: writing into a reserved collection only with its writer key."""
    from storage import sammlungen
    row = _presented_tenant_key(request, db)
    sammlungen.ziel_pruefen(collection_id, getattr(row, "route_profile", None))


def _is_profile_account(current_user, row) -> bool:
    """current_user is the machine account of this profiled key, not someone it acts for."""
    return (row is not None and not getattr(current_user, "_storage_on_behalf_of", False)
            and (getattr(current_user, "email", "") or "").lower()
            == f"{row.route_profile}.{row.tenant_id}@api".lower())


@router.post("/upload", response_model=StorageObjectResponse)
async def upload_file(
    request: Request,
    file: Optional[UploadFile] = File(None),
    original_filename: Optional[str] = Form(None),  # Required when file is omitted (path-only register mode)
    context: Optional[str] = Form(None),
    is_public: bool = Form(False),
    owner_email: Optional[str] = Form(None),
    collection_id: Optional[str] = Form(None),
    link_id: Optional[str] = Form(None),  # For linking related files
    analyze: bool = Form(False),  # LEGACY opt-in flag (prefer ai_mode). DEFAULT FALSE — no AI unless explicitly requested
    ai_mode: str = Form("none"),  # AI analysis mode. DEFAULT "none" — caller opts in explicitly: "safety", "vision", "full"
    reference_id: Optional[str] = Form(None),  # For Mac transcoding - reference to existing storage object
    hls_result: bool = Form(False),  # Flag to indicate this ZIP contains HLS transcoding result
    skip_ai_safety: bool = Form(False),  # Allow skipping AI safety check (LEGACY - use ai_mode="none")
    storage_mode: str = Form("copy"),  # "copy" (default), "reference", or "external"
    reference_path: Optional[str] = Form(None),  # Filesystem path when using reference mode
    external_uri: Optional[str] = Form(None),  # External URL when using external mode
    ai_file_path: Optional[str] = Form(None),  # Original file path for AI context (e.g., "/OnEal/2026/Helmets/file.jpg")
    ai_metadata: Optional[str] = Form(None),  # JSON string with semantic metadata for AI (brand, year, category, etc.)
    ai_context_text: Optional[str] = Form(None),  # Unstructured text for AI to parse and extract semantic tags
    ai_tasks: Optional[str] = Form(None),  # CSV/JSON list of steps: safety,vision,product,embedding,kg,notify
    ai_vision_mode: Optional[str] = Form(None),  # auto|generic|product
    ai_context_role: Optional[str] = Form(None),  # product|lifestyle|doc|other
    reuse_existing: bool = Form(True),  # Auto-detect duplicate uploads by filename+tenant+owner
    ttl_hours: Optional[int] = Form(None),  # Auto-delete after N hours (None = permanent)
    grant_scope: Optional[str] = Form(None),  # Post 5250: bind the new object to this scope (media_grants) in the same request
    private: bool = Form(False),  # Issue #420: set metadata_json.private_media → /storage/media serves this object only to owner/admin (403 for everyone else). Set AT UPLOAD to avoid the window where a confidential file is enumerable before a follow-up PATCH lands.
    transcribe_audio: bool = Form(False),  # Video: demux audio + transcribe via api-ai → audio_transcript (needs an analysis ai_mode)
    encrypted: bool = Form(False),  # #3230: store ciphertext only (KMS envelope); implies private, no AI/thumbnails/transcoding
    visibility_level: Optional[str] = Form(None),  # #3329: personal (tenant) | intern (instance); never anonymous
    x_compute_focal: Optional[str] = Header(None),  # Opt-in: "true"/"1" → compute face focal point at upload (images only, AI-cost-free, default off)
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user),
    api_key_header: Optional[str] = Security(_APIKeyHeader(name="X-API-KEY", auto_error=False)),
    tenant_id: Optional[str] = Depends(get_tenant_id),
):
    await _check_ingest_upload(request, db)
    if storage_mode not in ("copy", "reference", "external"):
        # #6448: "upstream" objects come only from the sync of a configured,
        # root-owned source, never from a request.
        raise HTTPException(status_code=422, detail={
            "error": "storage_mode must be copy, reference or external", "code": "storage_mode_ungueltig"})
    _sammlung_ziel(request, db, collection_id)  # #5611
    grant_scope = _upload_scopes(request, db, current_user, grant_scope)  # #4969, 6924/I5
    if not encrypted and await _privat_pflicht(db, current_user, grant_scope, owner_email):
        # Projekt 39 N1: a private account's upload is always stored encrypted,
        # whatever the caller asked for. Ways that cannot be encrypted are refused.
        # 7281/N4 (#6762): the one exception is a private, unanalysed reference
        # to a video in the customer's own "Webseiten-Medien" area.
        ausnahme = (
            storage_mode == "reference" and file is None and private and not is_public
            and ai_mode == "none"
            and not (external_uri or hls_result or reference_id or owner_email or analyze
                     or ai_tasks or transcribe_audio or visibility_level)
            and _webseiten_medien.video_erlaubt(reference_path, _origin_tenant.trusted(db)))
        if not ausnahme:
            if storage_mode != "copy" or reference_path or external_uri:
                raise _privat_unverschluesselt(f"storage_mode={storage_mode}")
            if hls_result or reference_id:
                raise _privat_unverschluesselt("an HLS result")
            if owner_email:
                raise _privat_unverschluesselt("an upload for another owner (owner_email)")
            if file is None:
                raise _privat_unverschluesselt("a path-only upload")
            encrypted = True
    if encrypted:
        _check_encrypted_upload(storage_mode, reference_path, external_uri, hls_result, reference_id,
                                owner_email, file)
    _check_reference_upload(storage_mode, reference_path, current_user, db)
    _check_view_proof(storage_mode, reference_path, tenant_id, db)
    # #4763: legacy analyze=true means safety, which costs like the rest (M2)
    _ki_recht.pruefen(request, db, verlangt=not encrypted and (
        _ki_recht.modus_kostet(ai_mode) or (bool(analyze) and not skip_ai_safety)))
    visibility_level = _check_level_request(visibility_level, private, encrypted)
    if visibility_level:
        is_public = False  # #3329: a level is never public
    # #3032 (Befund 107): external_uri was stored unchecked and later fetched
    # by /data-uri with a plain client — a full-response SSRF. Refuse URLs that
    # are not http(s) or that resolve to a non-public or own address now; the
    # connect-time guard in safe_fetch still applies on every later fetch.
    if external_uri:
        from storage.safe_fetch import OutboundBlocked, check_url_resolvable
        try:
            check_url_resolvable(external_uri)
        except OutboundBlocked as exc:
            raise HTTPException(status_code=400, detail={"error": str(exc), "code": "outbound_blocked"})
    if not (reference_id and hls_result):
        _reject_scope_for_foreign_owner(grant_scope, owner_email, current_user)
    import logging
    glogger = logging.getLogger("gunicorn.error")

    # === Path-only register mode (no multipart bytes) ===
    # When storage_mode=reference AND reference_path is set AND file is omitted,
    # read the file directly from the local filesystem. Saves bandwidth for
    # same-host sync scripts uploading large GLB/PLY files.
    from pathlib import Path as _Path  # local alias — Path is locally rebound later in this function
    if file is None:
        if storage_mode != "reference" or not reference_path:
            raise HTTPException(
                status_code=400,
                detail="file is required unless storage_mode=reference AND reference_path is provided",
            )
        ref_p = _Path(reference_path)
        if not ref_p.is_absolute():
            raise HTTPException(status_code=400, detail="reference_path must be absolute")
        try:
            if not ref_p.exists() or not ref_p.is_file():
                raise HTTPException(status_code=404, detail=f"reference_path not found: {reference_path}")
            data = ref_p.read_bytes()
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"storage-api cannot read {reference_path}")
        derived_filename = original_filename or ref_p.name
        # Derive MIME from real file extension (reference_path) — caller's original_filename
        # may be a relpath-token without extension; we want a usable Content-Type.
        import mimetypes as _mimetypes
        _guessed, _ = _mimetypes.guess_type(str(ref_p))
        # Build a minimal pseudo-UploadFile shim so downstream code can use file.filename / file.content_type
        class _PathOnlyFile:
            filename = derived_filename
            content_type = _guessed  # None falls back to libmagic / suffix detection downstream
        file = _PathOnlyFile()  # type: ignore[assignment]
        glogger.error(f"🚀 UPLOAD_FILE [path-only]: size={len(data)}, ref={reference_path}")
    else:
        # Normal multipart upload. (The former /tmp/upload_debug.log wrote every
        # filename to ext4 — gone, #3230.) Encrypted uploads never log the name.
        if encrypted:
            glogger.error("🚀 UPLOAD_FILE ENTRY POINT: encrypted upload")
        else:
            glogger.error(f"🚀🚀🚀 UPLOAD_FILE ENTRY POINT: filename={file.filename}")
        data = await file.read()
        glogger.error(f"🚀 UPLOAD_FILE: after read, size={len(data)}")

    if encrypted:
        return await _store_encrypted_upload(
            request, db, current_user, tenant_id, data=data, filename=file.filename or "",
            content_type=getattr(file, "content_type", None), context=context,
            collection_id=collection_id, link_id=link_id, ttl_hours=ttl_hours, grant_scope=grant_scope)

    try:
        # Special handling for HLS results: get tenant/owner from original video
        if reference_id and hls_result:
            print(f"📦 HLS Result Upload: reference_id={reference_id}, getting tenant from original video")
            try:
                reference_id_int = int(reference_id)
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail=f"Invalid reference_id format: {reference_id}")

            # Find original video to get tenant and owner
            original_video = db.query(StorageObject).filter(StorageObject.id == reference_id_int).first()
            if not original_video:
                raise HTTPException(status_code=404, detail=f"Original video {reference_id} not found")
            # #2915: an HLS result may only be attached by the video's owner or
            # an operator (the transcoding service uploads with the master key).
            # Before, any authenticated key could overwrite a foreign tenant's
            # HLS directory and hls_url.
            if not (
                getattr(current_user, "id", None) == original_video.owner_user_id
                or _is_privileged_admin(current_user, db)
                or _key_may_attach_hls(api_key_header, db)
            ):
                raise HTTPException(status_code=404, detail=f"Original video {reference_id} not found")

            # Use tenant and owner from original video
            tenant_id = original_video.tenant_id
            target_owner_id = original_video.owner_user_id
            print(f"📦 Using tenant '{tenant_id}' and owner {target_owner_id} from original video {reference_id_int}")
        else:
            # Normal upload: require authentication
            if not current_user:
                raise HTTPException(status_code=401, detail="Authentication required")
            if not tenant_id:
                raise HTTPException(status_code=400, detail="Tenant ID required")

            # Resolve target owner
            target_owner_id = current_user.id

        if owner_email and not (reference_id and hls_result):
            if not _may_set_owner_email(current_user, api_key_header, db):
                raise HTTPException(status_code=403, detail="Only admin may set owner_email")
            owner = db.query(User).filter(User.email == owner_email).first()
            if not owner:
                owner = User(
                    email=owner_email,
                    display_name=owner_email.split("@")[0],
                    password_hash="",
                    api_key=generate_api_key(),
                    trust_level=settings.NEW_USER_TRUST_LEVEL,
                    device_ids=[],
                )
                db.add(owner)
                db.commit()
                db.refresh(owner)
            target_owner_id = owner.id

        # Auto-resolve original video if HLS result arrives without explicit reference_id
        if not reference_id and hls_result:
            try:
                q = db.query(StorageObject).filter(
                    StorageObject.owner_user_id == target_owner_id,
                    StorageObject.tenant_id == tenant_id
                )
                if link_id:
                    # Support semicolon-separated link_ids (use literal + for SQLite)
                    from sqlalchemy import literal
                    pattern = literal(';') + StorageObject.link_id + literal(';')
                    q = q.filter(pattern.like(f'%;{link_id};%'))
                q = q.filter(StorageObject.mime_type.isnot(None)).filter(StorageObject.mime_type.like("video/%"))
                candidate = q.order_by(StorageObject.created_at.desc()).first()
                if candidate:
                    reference_id = str(candidate.id)
                    reference_id_int = candidate.id
                    original_video = candidate
                    print(f"📦 Auto-resolved original video by {'link_id' if link_id else 'owner'}: {reference_id}")
            except Exception as _e:
                print(f"📦 WARN: Auto-resolve original video failed: {_e}")

        # Handle Mac transcoding completion: process HLS ZIP and add to original video
        print(f"🔍 DEBUG: reference_id={reference_id}, context={context}, hls_result={hls_result}")
        if reference_id and hls_result:
            # original_video was already loaded above when getting tenant/owner
            print(f"📦 Found original video: {original_video.original_filename}")
            print(f"📦 Processing HLS ZIP: {file.filename}")
            
            # Create temporary ZIP entry for processing
            temp_zip = await save_file_and_record(
                db,
                owner_user_id=target_owner_id,
                data=data,
                original_filename=file.filename,
                context="Temporary HLS ZIP for processing",
                is_public=False,  # Keep it private
                collection_id=None,
                link_id=None,
                tenant_id=tenant_id,
            )
            
            # Mark as HLS result for automatic processing
            if hls_result:
                if not temp_zip.metadata_json:
                    temp_zip.metadata_json = {}
                temp_zip.metadata_json['is_hls_result'] = True
                temp_zip.metadata_json['original_video_id'] = reference_id_int
                print(f"📦 Created temporary HLS ZIP: {temp_zip.id} -> will extract to original video {reference_id_int}")
            
            db.commit()
            db.refresh(temp_zip)
            saved_obj = temp_zip
            
            # Process the HLS ZIP directly (avoid transcoding loop)
            hls_error = None
            try:
                from storage.service import validate_and_extract_hls_zip
                from pathlib import Path
                
                print(f"📦 DIRECT HLS processing for {temp_zip.id} - avoiding transcoding loop")

                # Get file path and extract HLS into ORIGINAL video's basename directory
                file_path = generic_storage.absolute_path_for_key(temp_zip.object_key, temp_zip.tenant_id)
                original_basename = Path(original_video.object_key).stem
                hls_extract_dir = file_path.parent / original_basename
                
                validation_result = validate_and_extract_hls_zip(file_path, hls_extract_dir)
                
                if validation_result["valid"]:
                    # Update original video with HLS URL (prefer VOD domain for playback)
                    hls_url = build_hls_url(tenant_id, hls_extract_dir.name)
                    original_video.hls_url = hls_url
                    
                    if validation_result.get("width"):
                        original_video.width = validation_result["width"]
                    if validation_result.get("height"):
                        original_video.height = validation_result["height"]
                    if validation_result.get("duration_seconds"):
                        original_video.duration_seconds = validation_result["duration_seconds"]
                    if validation_result.get("bit_rate"):
                        original_video.bit_rate = validation_result["bit_rate"]
                    # Persist HLS metadata for admin UI (variant count, quality list)
                    try:
                        if original_video.metadata_json is None:
                            original_video.metadata_json = {}
                        quality_list = validation_result.get("quality_streams") or []
                        original_video.metadata_json["hls_variant_count"] = len(quality_list)
                        original_video.metadata_json["hls_quality_streams"] = quality_list
                        # Optionally read Mac status.json if provided in the ZIP
                        status_json_path = hls_extract_dir / "status.json"
                        if status_json_path.exists():
                            try:
                                with open(status_json_path, "r") as sf:
                                    status_data = json.load(sf)
                                # Map a few useful fields
                                if isinstance(status_data, dict):
                                    hw = status_data.get("hardwareAcceleration") or status_data.get("hw_accel")
                                    if hw:
                                        original_video.metadata_json["mac_hw_accel"] = hw
                                    br_mode = status_data.get("bitrateMode") or status_data.get("rate_control")
                                    if br_mode:
                                        original_video.metadata_json["mac_bitrate_mode"] = br_mode
                                    codec_profile = status_data.get("codecProfile") or status_data.get("profile")
                                    if codec_profile:
                                        original_video.metadata_json["mac_codec_profile"] = codec_profile
                            except Exception:
                                pass
                    except Exception:
                        pass
                    
                    # Mark transcoding as completed
                    original_video.transcoding_status = "completed"
                    
                    db.commit()
                    print(f"📦 SUCCESS: Original video {original_video.id} updated with HLS URL: {hls_url}")
                    print(f"📦 Transcoding status set to: completed")
                    
                    # Delete ZIP file and temp entry
                    try:
                        file_path.unlink()
                        print(f"📦 ZIP file deleted: {file_path}")
                    except:
                        pass
                        
                    db.delete(temp_zip)
                    db.commit()
                    print(f"📦 Temporary ZIP entry deleted: {temp_zip.id}")
                    
                    saved_obj = original_video
                else:
                    print(f"📦 ERROR: HLS ZIP validation failed: {validation_result}")
                    hls_error = validation_result.get("error") or "invalid HLS zip"

            except Exception as e:
                print(f"📦 ERROR processing HLS ZIP: {e}")
                hls_error = "HLS zip processing failed"

            # #3042: a rejected HLS ZIP left the temp object and its file behind.
            # Clean up and say so; the video's existing HLS output is untouched
            # (validate_and_extract_hls_zip only swaps in a valid result).
            if saved_obj is temp_zip:
                try:
                    generic_storage.absolute_path_for_key(temp_zip.object_key, temp_zip.tenant_id).unlink(missing_ok=True)
                except Exception:
                    pass
                try:
                    db.delete(temp_zip)
                    db.commit()
                except Exception:
                    db.rollback()
                raise HTTPException(status_code=422, detail={"error": hls_error or "invalid HLS zip", "code": "hls_invalid"})
                
            # Return immediately after HLS processing (successful or failed) - avoid normal upload pipeline
            _resp = StorageObjectResponse.from_orm(saved_obj)
            _resp.grant_scope = _bind_on_upload(db, saved_obj, grant_scope, current_user)
            _hydrate_storage_urls(_resp, saved_obj, request)
            return _resp
        else:
            # Normal upload logic
            existing = None
            if reuse_existing:
                # Check for existing upload by URI or filename (not checksum)
                existing_q = db.query(StorageObject).filter(
                    StorageObject.owner_user_id == target_owner_id,
                    StorageObject.tenant_id == tenant_id,
                )

                # Match by external_uri if provided, otherwise by filename
                if external_uri:
                    existing_q = existing_q.filter(StorageObject.external_uri == external_uri)
                    existing = existing_q.order_by(StorageObject.created_at.desc()).first()
                    if existing:
                        print(f"♻️  Reusing existing storage object {existing.id} (external_uri match: {external_uri})")
                elif file.filename:
                    existing_q = existing_q.filter(StorageObject.original_filename == file.filename)
                    existing = existing_q.order_by(StorageObject.created_at.desc()).first()
                    if existing:
                        print(f"♻️  Reusing existing storage object {existing.id} (filename match: {file.filename})")

            # Build AI context metadata from parameters
            ai_context_metadata = {}
            if ai_file_path:
                ai_context_metadata["file_path"] = ai_file_path
            if collection_id:
                ai_context_metadata["collection_id"] = collection_id
            if ai_metadata:
                try:
                    ai_context_metadata["metadata"] = json.loads(ai_metadata)
                except json.JSONDecodeError:
                    pass  # Ignore invalid JSON
            if ai_context_text:
                ai_context_metadata["context_text"] = ai_context_text

            if existing:
                # IMMUTABILITY (Issue #772): /storage/media/{id} is referenced by
                # manifests, SHA-pinned URLs and published links. A same-named
                # upload must therefore NEVER change what an existing id serves.
                #   - identical bytes  -> safe replay: return the existing object
                #     untouched (keeps reuse_existing idempotent for sync scripts)
                #   - different bytes  -> create a NEW object instead of mutating
                #     the old one (Issue #512 lost an image exactly this way)
                import hashlib as _hl
                _incoming = _hl.sha256(data).hexdigest()
                if (existing.checksum or "") == _incoming:
                    glogger.error(f"♻️  Replay: identical content for object {existing.id} — returning it unchanged")
                    saved_obj = existing
                else:
                    glogger.error(
                        f"🛡️  Immutability guard: '{file.filename}' matches object {existing.id} by name but "
                        f"content differs ({(existing.checksum or '')[:8]} != {_incoming[:8]}) — creating a new object"
                    )
                    existing = None

            if not existing:
                try:
                    saved_obj = await save_file_and_record(
                    db,
                    owner_user_id=target_owner_id,
                    data=data,
                    original_filename=file.filename,
                    context=context,
                    is_public=is_public and not _abuse.enforcing(),  # #3329 c
                    collection_id=collection_id,
                    link_id=link_id,
                    storage_mode=storage_mode,
                    reference_path=reference_path,
                    external_uri=external_uri,
                    ai_context_metadata=ai_context_metadata if ai_context_metadata else None,
                    tenant_id=tenant_id,
                    mime_type=file.content_type,
                    ttl_hours=ttl_hours,
                    )
                except OSError as exc:
                    # A too-long name is the CALLER's problem and must say so. It used to
                    # surface as a bare 500, which points at the file rather than at the
                    # metadata field that actually caused it (3dApi, 2026-08-20). The
                    # context is now truncated upstream, so this is a backstop — but any
                    # remaining ENAMETOOLONG should still be answerable, not mysterious.
                    import errno as _errno
                    if exc.errno == _errno.ENAMETOOLONG:
                        raise HTTPException(status_code=400, detail={
                            "error": "the generated filename exceeds the filesystem limit — shorten the context parameter",
                            "code": "filename_too_long",
                        })
                    raise

            # Attach tenant_id derived from API key for downstream KG processing
            try:
                tenant_from_key = tenant_id_for_api_key(api_key_header)
                if tenant_from_key:
                    if not saved_obj.metadata_json or not isinstance(saved_obj.metadata_json, dict):
                        saved_obj.metadata_json = {}
                    saved_obj.metadata_json["tenant_id"] = tenant_from_key
                    db.commit()
                    db.refresh(saved_obj)
            except Exception:
                pass

            # Issue #420: confidential upload → gate the media endpoint from the
            # very first request, no PATCH race window.
            if private:
                _mj_priv = dict(saved_obj.metadata_json or {})
                _mj_priv["private_media"] = True
                saved_obj.metadata_json = _mj_priv
                try:
                    db.commit()
                    db.refresh(saved_obj)
                except Exception:
                    db.rollback()

        if storage_mode == "reference":
            _references.record_baseline(saved_obj, db)  # #4561
        _apply_level(db, saved_obj, visibility_level)  # #3329
        if is_public and _abuse.enforcing():
            await _abuse.request_public(db, saved_obj, "upload_public")
        elif is_public:
            _abuse.shadow_soon(saved_obj, "upload_public")

        # --- AI Analysis handled by async worker system (check_safety_ai.py) ---
        # The async worker will perform comprehensive analysis with unified Gemini prompt

        # --- Safety-First Workflow (AI safety checks + transcoding for all supported media) ---
        # SKIP transcoding for temporary HLS processing files to avoid infinite loops
        is_temp_hls = (saved_obj.context == "Temporary HLS ZIP for processing")
        is_mac_hls_result = (saved_obj.context == "Mac HLS Transcoding Result")

        glogger.error(f"🔍 TRANSCODING CHECK: saved_obj.id={saved_obj.id}, context='{saved_obj.context}', mime_type='{saved_obj.mime_type}', is_temp_hls={is_temp_hls}, is_mac_hls_result={is_mac_hls_result}")

        if not is_temp_hls and not is_mac_hls_result:
            glogger.error(f"📤 TRIGGERING transcoding for storage object {saved_obj.id}")
            from storage.service import enqueue_ai_safety_and_transcoding

            # Opt-in audio transcription: persist the flag so the async video-analysis
            # task demuxes + transcribes (only fires when an analysis ai_mode runs).
            if transcribe_audio:
                _mj = dict(saved_obj.metadata_json or {})
                _mj["transcribe_audio"] = True
                saved_obj.metadata_json = _mj
                try:
                    db.commit()
                except Exception:
                    db.rollback()

            # DEFAULT IS NO AI PROCESSING. Callers opt in explicitly per upload —
            # storage is a generic media store; each app (Wanderlaut etc.) requests
            # exactly the checks it wants. Saves time/cost on the common path.
            # Opt-in via modern ai_mode ("safety"/"vision"/"full") OR legacy analyze=True.
            effective_ai_mode = ai_mode
            if ai_mode in ("safety", "vision", "full"):
                pass  # explicit modern opt-in
            elif analyze:
                # legacy opt-in (analyze=True, no modern ai_mode) → safety
                effective_ai_mode = "safety"
            else:
                effective_ai_mode = "none"
            if skip_ai_safety and ai_mode not in ("safety", "vision", "full"):
                # legacy hard skip wins unless a modern ai_mode was explicitly set
                effective_ai_mode = "none"

            await enqueue_ai_safety_and_transcoding(
                saved_obj,
                db=db if 'db' in locals() else None,
                skip_ai_safety=skip_ai_safety,
                ai_mode=effective_ai_mode
            )
            glogger.error(f"✅ enqueue_ai_safety_and_transcoding COMPLETED for {saved_obj.id} (ai_mode={effective_ai_mode})")
        else:
            glogger.error(f"📦 SKIPPING transcoding for HLS result/processing file: {saved_obj.id} (context: {saved_obj.context})")
        

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")

    # Opt-in face focal point at upload (X-Compute-Focal: true). AI-cost-free,
    # images only, and strictly best-effort — a detection failure must never
    # break the upload itself.
    if str(x_compute_focal or "").strip().lower() in ("1", "true", "yes") \
            and (saved_obj.mime_type or "").lower().startswith("image/"):
        try:
            _compute_and_store_focal(saved_obj, db, saved_obj.id)
        except Exception as _focal_exc:  # noqa: BLE001
            glogger.error(f"⚠️ X-Compute-Focal failed for {saved_obj.id} (upload unaffected): {_focal_exc}")

    _resp = StorageObjectResponse.from_orm(saved_obj)
    _resp.grant_scope = _bind_on_upload(db, saved_obj, grant_scope, current_user)
    _hydrate_storage_urls(_resp, saved_obj, request)
    return _resp


class RemoteFetchRequest(BaseModel):
    url: str
    context: Optional[str] = None
    is_public: bool = False
    owner_email: Optional[str] = None
    collection_id: Optional[str] = None
    link_id: Optional[str] = None
    filename: Optional[str] = None
    analyze: bool = False
    grant_scope: Optional[str] = None  # Post 5250: bind the fetched object to this scope
    private: bool = False  # #3030: metadata_json.private_media at creation, as on /upload
    visibility_level: Optional[str] = None  # #3329: personal | intern


@router.post("/fetch", response_model=StorageObjectResponse)
async def fetch_and_store_remote(
    payload: RemoteFetchRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    _sammlung_ziel(request, db, payload.collection_id)  # #5611
    _fetch_scope = _upload_scopes(request, db, current_user, payload.grant_scope)  # #4969, 6924/I5
    if await _privat_pflicht(db, current_user, _fetch_scope, payload.owner_email):
        # Projekt 39 N1: /fetch stores what a remote server sends, unencrypted.
        raise _privat_unverschluesselt("a remote fetch")
    _ki_recht.pruefen(request, db, verlangt=bool(payload.analyze))  # #4763
    payload.visibility_level = _check_level_request(payload.visibility_level, payload.private)
    if payload.visibility_level:
        payload.is_public = False  # #3329
    # Resolve target owner
    target_owner_id = current_user.id
    if payload.owner_email:
        _reject_scope_for_foreign_owner(_fetch_scope, payload.owner_email, current_user)
        # 6924/I5: same gate as /upload (#1960). trust_level admin alone is
        # every key acting as system@api.
        if not _may_set_owner_email(current_user, api_key_header, db):
            raise HTTPException(status_code=403, detail="Only admin may set owner_email")
        owner = db.query(User).filter(User.email == payload.owner_email).first()
        if not owner:
            owner = User(
                email=payload.owner_email,
                display_name=payload.owner_email.split("@")[0],
                password_hash="",
                api_key=generate_api_key(),
                trust_level=settings.NEW_USER_TRUST_LEVEL,
                device_ids=[],
            )
            db.add(owner)
            db.commit()
            db.refresh(owner)
        target_owner_id = owner.id

    # Download the remote file
    try:
        from storage.safe_fetch import check_url, safe_async_client  # #2912
        check_url(payload.url)
        async with safe_async_client(timeout=20.0) as client:
            # Many CDNs (e.g., Wikimedia) require a proper User-Agent and may return errors for missing headers
            request_headers = {
                "User-Agent": "3DPresenter/1.0 (+https://arkturian.com; contact: support@arkturian.com)",
                "Accept": "image/*,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }

            target_url = payload.url
            resp = await client.get(target_url, headers=request_headers)
            
            # Wikimedia 'thumb' fallback: convert thumbnail URL to original file URL if the CDN refuses the thumb
            if resp.status_code >= 400:
                parsed = urlparse(target_url)
                if parsed.netloc.endswith("upload.wikimedia.org") and "/thumb/" in parsed.path:
                    # Convert /wikipedia/commons/thumb/A/AB/Name.jpg/1280px-Name.jpg -> /wikipedia/commons/A/AB/Name.jpg
                    try:
                        path = parsed.path
                        path = path.replace("/wikipedia/commons/thumb/", "/wikipedia/commons/")
                        # Drop the last segment (e.g., 1280px-Name.jpg)
                        if "/" in path:
                            path = path.rsplit("/", 1)[0]
                        fallback_url = urlunparse(parsed._replace(path=path, query=""))
                        resp = await client.get(fallback_url, headers=request_headers)
                        target_url = fallback_url
                    except Exception:
                        pass

            if resp.status_code >= 400:
                # Wikimedia final fallback via Special:FilePath
                parsed2 = urlparse(target_url)
                if parsed2.netloc.endswith("upload.wikimedia.org"):
                    try:
                        file_name_guess = None
                        path_parts = parsed2.path.strip('/').split('/')
                        # Expect formats:
                        # - wikipedia/commons/thumb/<h1>/<h2>/<filename>/<size_px-filename>
                        # - wikipedia/commons/<h1>/<h2>/<filename>
                        if 'thumb' in path_parts:
                            # filename is after the two hash parts
                            # e.g. ['wikipedia','commons','thumb','4','4f','Red_Bull.jpg','1280px-Red_Bull.jpg']
                            try:
                                idx = path_parts.index('thumb')
                                file_name_guess = path_parts[idx + 3]
                            except Exception:
                                pass
                        if not file_name_guess and len(path_parts) >= 5 and path_parts[0] == 'wikipedia' and path_parts[1] == 'commons':
                            file_name_guess = path_parts[4]

                        if file_name_guess:
                            special_url = f"https://commons.wikimedia.org/wiki/Special:FilePath/{file_name_guess}"
                            resp = await client.get(special_url, headers=request_headers)
                            target_url = special_url
                    except Exception:
                        pass

            if resp.status_code >= 400:
                raise HTTPException(status_code=resp.status_code, detail=f"Fetch failed: {resp.text[:200]}")
            data = resp.content
            if len(data) == 0:
                raise HTTPException(status_code=422, detail="Fetched empty response body")
            # Limit size
            if len(data) > settings.MAX_FILE_SIZE:
                raise HTTPException(status_code=413, detail="Remote file too large")
            content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0].strip()

        # Derive filename
        filename = payload.filename
        if not filename:
            parsed = urlparse(target_url)
            path_name = (parsed.path or "/").rstrip("/").split("/")[-1]
            filename = path_name or "downloaded"
            # Ensure an extension for common image types if missing
            if "." not in filename:
                if content_type == "image/jpeg":
                    filename += ".jpg"
                elif content_type == "image/png":
                    filename += ".png"
                elif content_type == "image/webp":
                    filename += ".webp"

        saved_obj = await save_file_and_record(
            db,
            owner_user_id=target_owner_id,
            data=data,
            original_filename=filename,
            context=payload.context,
            is_public=payload.is_public and not _abuse.enforcing(),  # #3329 c
            collection_id=payload.collection_id,
            link_id=payload.link_id,
            tenant_id=tenant_id,
        )
        if payload.private:
            _mj_f = dict(saved_obj.metadata_json or {})
            _mj_f["private_media"] = True
            saved_obj.metadata_json = _mj_f
            db.commit()
            db.refresh(saved_obj)
        _apply_level(db, saved_obj, payload.visibility_level)
        if payload.is_public and _abuse.enforcing():
            await _abuse.request_public(db, saved_obj, "upload_public")
        elif payload.is_public:
            _abuse.shadow_soon(saved_obj, "upload_public")

        # Attach tenant_id derived from API key for downstream KG processing
        try:
            tenant_from_key = tenant_id_for_api_key(api_key_header)
            if tenant_from_key:
                if not saved_obj.metadata_json or not isinstance(saved_obj.metadata_json, dict):
                    saved_obj.metadata_json = {}
                saved_obj.metadata_json["tenant_id"] = tenant_from_key
                db.commit()
                db.refresh(saved_obj)
        except Exception:
            pass

        # Optional analysis and safety pipeline
        if payload.analyze:
            try:
                # Build AI context from upload parameters
                ai_context = {}
                if ai_file_path:
                    ai_context["file_path"] = ai_file_path
                if ai_metadata:
                    try:
                        ai_context["metadata"] = json.loads(ai_metadata)
                    except:
                        pass
                if ai_context_text:
                    ai_context["context_text"] = ai_context_text

                analysis_result = await analyze_content(
                    data,
                    saved_obj.mime_type,
                    context=ai_context if ai_context else None
                )

                # Save comprehensive AI analysis results
                saved_obj.ai_category = analysis_result.get("category")
                saved_obj.ai_danger_potential = analysis_result.get("danger_potential")

                # Safety information (detailed)
                if "safety_info" in analysis_result:
                    saved_obj.safety_info = analysis_result.get("safety_info")
                    # Also set legacy field for backward compatibility
                    safety_info = analysis_result.get("safety_info", {})
                    saved_obj.ai_safety_rating = "safe" if safety_info.get("isSafe", True) else "unsafe"

                # Media analysis results
                saved_obj.ai_title = analysis_result.get("ai_title")
                saved_obj.ai_subtitle = analysis_result.get("ai_subtitle")
                saved_obj.ai_tags = analysis_result.get("ai_tags", [])  # Simple tags array for display
                saved_obj.ai_collections = analysis_result.get("ai_collections", [])

                # Store extracted tags and embedding info for Knowledge Graph
                if "extracted_tags" in analysis_result or "embedding_info" in analysis_result:
                    # Create new dict to ensure SQLAlchemy detects the change
                    context_meta = saved_obj.ai_context_metadata.copy() if saved_obj.ai_context_metadata else {}
                    context_meta["extracted_tags"] = analysis_result.get("extracted_tags", {})
                    context_meta["embedding_info"] = analysis_result.get("embedding_info", {})
                    context_meta["mode"] = analysis_result.get("mode", "")
                    context_meta["prompt"] = analysis_result.get("prompt", "")
                    context_meta["response"] = analysis_result.get("ai_response", "")
                    saved_obj.ai_context_metadata = context_meta  # Reassign to trigger SQLAlchemy change detection

                db.commit()
                db.refresh(saved_obj)
            except Exception as e:
                print(f"❌ AI Analysis failed: {e}")
                import traceback
                traceback.print_exc()
                pass

        from storage.service import enqueue_ai_safety_and_transcoding
        try:
            # #4763 M1: without ai_mode the enqueue defaulted to "full", so every
            # fetch queued a paid analysis, analyze=false included.
            await enqueue_ai_safety_and_transcoding(saved_obj, ai_mode="full" if payload.analyze else "none")
        except Exception:
            pass

        _resp = StorageObjectResponse.from_orm(saved_obj)
        _hydrate_storage_urls(_resp, saved_obj, request)
        _resp.grant_scope = _bind_on_upload(db, saved_obj, _fetch_scope, current_user)
        return _resp

    except HTTPException:
        raise
    except Exception as e:
        from storage.safe_fetch import OutboundBlocked
        if isinstance(e, OutboundBlocked) or isinstance(getattr(e, "__cause__", None), OutboundBlocked):
            raise HTTPException(status_code=400, detail={"error": "url not allowed", "code": "outbound_blocked"})
        raise HTTPException(status_code=500, detail=f"Fetch-and-store failed: {str(e)}")

@router.post("/objects/{object_id}/analyze", response_model=StorageObjectResponse)
async def analyze_existing_object(
    object_id: int,
    request: Request,
    ai_context_text: Optional[str] = Query(None, description="Optional context hint for AI"),
    ai_tasks: Optional[str] = Query(None, description="CSV/JSON list: safety,vision,product,embedding,kg,notify"),
    ai_vision_mode: Optional[str] = Query(None, description="auto|generic|product"),
    ai_context_role: Optional[str] = Query(None, description="product|lifestyle|doc|other"),
    ai_metadata: Optional[str] = Query(None, description="JSON with domain metadata (e.g., brand, model, features)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    _refuse_encrypted(obj)
    if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Forbidden")
    _ki_recht.pruefen(request, db, verlangt=True)  # #4763

    try:
        file_path = generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id)
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="File missing from storage")

        with open(file_path, "rb") as f:
            data = f.read()

        # Build AI context if provided
        ai_context = None
        if ai_context_text:
            ai_context = {"context_text": ai_context_text}
        if ai_metadata:
            try:
                import json as _json
                meta = _json.loads(ai_metadata)
                if ai_context is None:
                    ai_context = {}
                ai_context["metadata"] = meta
            except Exception:
                pass

        analysis_result = await analyze_content(
            data,
            obj.mime_type,
            context=ai_context,
            vision_mode=ai_vision_mode or "auto",
            ai_tasks_str=ai_tasks,
            context_role=ai_context_role,
        )

        # Save comprehensive AI analysis results
        obj.ai_category = analysis_result.get("category")
        obj.ai_danger_potential = analysis_result.get("danger_potential")

        # Safety information (detailed)
        if "safety_info" in analysis_result:
            obj.safety_info = analysis_result.get("safety_info")
            # Also set legacy field for backward compatibility
            safety_info = analysis_result.get("safety_info", {})
            obj.ai_safety_rating = "safe" if safety_info.get("isSafe", True) else "unsafe"

        # Media analysis results
        obj.ai_title = analysis_result.get("ai_title")
        obj.ai_subtitle = analysis_result.get("ai_subtitle")
        obj.ai_tags = analysis_result.get("ai_tags", [])  # Simple tags array for display
        obj.ai_collections = analysis_result.get("ai_collections", [])

        # Store extracted tags and embedding info for Knowledge Graph
        if "extracted_tags" in analysis_result or "embedding_info" in analysis_result:
            # Create new dict to ensure SQLAlchemy detects the change
            context_meta = obj.ai_context_metadata.copy() if obj.ai_context_metadata else {}
            context_meta["extracted_tags"] = analysis_result.get("extracted_tags", {})
            context_meta["embedding_info"] = analysis_result.get("embedding_info", {})
            context_meta["mode"] = analysis_result.get("mode", "")
            context_meta["prompt"] = analysis_result.get("prompt", "")
            context_meta["response"] = analysis_result.get("ai_response", "")
            obj.ai_context_metadata = context_meta  # Reassign to trigger SQLAlchemy change detection

        db.commit()
        db.refresh(obj)

        # CRITICAL: Trigger Knowledge Graph Pipeline after AI analysis
        # This creates embeddings and processes image URIs from the AI analysis
        try:
            import sys
            from knowledge_graph.pipeline import kg_pipeline

            # #3243: no more /tmp/kg_pipeline_debug.log — it held whole KG
            # entries (content excerpts) world-readable. stderr/journal only.
            print(f"🎯 Triggering Knowledge Graph Pipeline for object {obj.id}", file=sys.stderr, flush=True)
            kg_entry = await kg_pipeline.process_storage_object(obj, db)

            if kg_entry:
                print(f"✅ Knowledge Graph Pipeline completed for object {obj.id}", file=sys.stderr, flush=True)
            else:
                print(f"⚠️ Knowledge Graph Pipeline returned None for object {obj.id}", file=sys.stderr, flush=True)
        except Exception as kg_error:
            # Don't fail the entire request if KG processing fails
            # Just log the error and continue
            print(f"❌ Knowledge Graph Pipeline failed for object {obj.id}: {kg_error}", file=sys.stderr, flush=True)
            import traceback
            traceback.print_exc()

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")

    _resp = StorageObjectResponse.from_orm(obj)
    _hydrate_storage_urls(_resp, obj, request)
    return _resp


@router.get("/asset-refs")
def get_asset_variant_references(
    link_id: Optional[str] = Query(None, description="Group assets by link; bypasses owner scope"),
    collection_id: Optional[str] = Query(None, description="Filter by collection_id if link_id not provided"),
    object_id: Optional[int] = Query(None, description="Pin to a specific storage object id"),
    role: Optional[str] = Query(None, description="Filter by metadata_json.role (e.g., hero|detail|lifestyle)"),
    mine: bool = True,
    limit: int = Query(100, ge=1, le=5000),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """Return simplified image/video variant URLs for use in design/print (e.g., Figma).

    Mapping rules:
    - Images: thumb -> thumbnail_url, preview -> webview_url or thumbnail_url, print -> original file_url
    - Videos: hls -> detected master.m3u8, posterThumb -> thumbnail_url, posterPreview -> webview_url or thumbnail_url, print -> original file_url
    Access scope mirrors /storage/list: if link_id is provided we do not restrict by owner; otherwise owner-only unless admin with mine=false.
    """
    # Base query similar to /list
    q = db.query(StorageObject)

    # Filter by tenant_id first for performance
    q = q.filter(StorageObject.tenant_id == tenant_id)

    if object_id is not None:
        q = q.filter(StorageObject.id == object_id)
    elif link_id:
        # Support semicolon-separated link_ids (use literal + for SQLite)
        from sqlalchemy import literal
        pattern = literal(';') + StorageObject.link_id + literal(';')
        q = q.filter(pattern.like(f'%;{link_id};%'))
    elif collection_id:
        q = q.filter(StorageObject.collection_id == collection_id)
    elif not mine and _is_privileged_admin(current_user, db):
        pass
    else:
        q = q.filter(StorageObject.owner_user_id == current_user.id)

    results = q.order_by(StorageObject.created_at.desc()).limit(limit).all()

    items: List[dict] = []

    for obj in results:
        # Enforce access: allow owner, public, or admin
        try:
            if not _row_visible(obj, current_user, db):
                continue
        except Exception:
            continue  # fail closed (#2282): an access check that throws must not admit the row

        # Optional role filter from metadata_json
        obj_role = None
        try:
            if obj.metadata_json and isinstance(obj.metadata_json, dict):
                obj_role = obj.metadata_json.get("role")
        except Exception:
            obj_role = None
        if role and (obj_role or "").lower() != role.lower():
            continue

        mime = (obj.mime_type or "").lower()
        mime_major = mime.split("/")[0] if "/" in mime else mime

        # Construct original file URL with checksum for cache-busting
        try:
            from config import settings as _settings
            base = _settings.BASE_URL.rstrip("/")
        except Exception:
            base = "https://api-storage.arkturian.com"
        file_url = f"{base}/uploads/storage/media/{obj.object_key}"
        if getattr(obj, "checksum", None):
            sep = "&" if "?" in file_url else "?"
            file_url = f"{file_url}{sep}v={obj.checksum}"

        # Detect HLS for videos (mirrors logic used in listing)
        hls_url = None
        try:
            path = generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id)
            basename = Path(obj.object_key).stem
            hls_dir_path = path.parent / basename
            master = hls_dir_path / "master.m3u8"
            if master.exists():
                hls_url = _hls_zugang.url_fuer(obj, build_hls_url(obj.tenant_id or tenant_id, basename))  # #6125
        except Exception:
            pass

        if mime_major == "image":
            item = {
                "id": obj.id,
                "type": "image",
                "role": obj_role,
                "variants": {
                    "thumb": getattr(obj, "thumbnail_url", None),
                    "preview": getattr(obj, "webview_url", None) or getattr(obj, "thumbnail_url", None),
                    "print": file_url,
                },
                "width": getattr(obj, "width", None),
                "height": getattr(obj, "height", None),
                "link_id": getattr(obj, "link_id", None),
                "collection_id": getattr(obj, "collection_id", None),
            }
            items.append(item)
        elif mime_major == "video":
            item = {
                "id": obj.id,
                "type": "video",
                "role": obj_role,
                "video": {
                    "hls": hls_url,
                    "posterThumb": getattr(obj, "thumbnail_url", None),
                    "posterPreview": getattr(obj, "webview_url", None) or getattr(obj, "thumbnail_url", None),
                    "print": file_url,
                },
                "width": getattr(obj, "width", None),
                "height": getattr(obj, "height", None),
                "duration": getattr(obj, "duration_seconds", None),
                "link_id": getattr(obj, "link_id", None),
                "collection_id": getattr(obj, "collection_id", None),
            }
            items.append(item)
        else:
            # For other mime types, still expose original as print and thumbnail if available
            item = {
                "id": obj.id,
                "type": mime_major or "other",
                "role": obj_role,
                "variants": {
                    "thumb": getattr(obj, "thumbnail_url", None),
                    "preview": getattr(obj, "webview_url", None) or getattr(obj, "thumbnail_url", None),
                    "print": file_url,
                },
                "link_id": getattr(obj, "link_id", None),
                "collection_id": getattr(obj, "collection_id", None),
            }
            items.append(item)

    return {"count": len(items), "results": items}


class BatchAssetQuery(BaseModel):
    link_id: str
    role: Optional[str] = None


class BatchAssetRequest(BaseModel):
    queries: List[BatchAssetQuery]


@router.post("/asset-refs/batch")
def get_asset_variant_references_batch(
    payload: BatchAssetRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """Batch resolve asset variants for multiple link_ids.

    This endpoint is optimized for performance when resolving many assets at once.
    Uses a single SQL query with IN clause instead of multiple individual queries.

    Returns: Dict mapping link_id to asset data (same format as /asset-refs endpoint)
    """
    if not payload.queries:
        return {"results": {}}

    # Extract all link_ids from queries
    link_ids = [q.link_id for q in payload.queries]

    # Single SQL query with IN clause for all link_ids
    q = db.query(StorageObject).filter(
        StorageObject.link_id.in_(link_ids),
        StorageObject.tenant_id == tenant_id
    )

    # Apply role filtering if any query specifies it (for simplicity, use first role filter)
    # In production, you might want to handle per-query role filtering differently
    role_filters = [q.role for q in payload.queries if q.role]
    if role_filters:
        # For now, if role is specified, filter to that role for all results
        # This is a simplification; you could implement more complex logic
        pass  # Role filtering happens per-item below

    # Execute query and fetch all results
    results = q.order_by(StorageObject.created_at.desc()).all()

    # Group results by link_id
    results_map: Dict[str, List[dict]] = {}

    for obj in results:
        # Enforce access: allow owner, public, or admin
        try:
            if not _row_visible(obj, current_user, db):
                continue
        except Exception:
            continue  # fail closed (#2282): an access check that throws must not admit the row

        obj_link_id = getattr(obj, "link_id", None)
        if not obj_link_id:
            continue

        # Optional role filter from metadata_json
        obj_role = None
        try:
            if obj.metadata_json and isinstance(obj.metadata_json, dict):
                obj_role = obj.metadata_json.get("role")
        except Exception:
            obj_role = None

        # Apply role filtering for this specific link_id query
        query_for_link = next((q for q in payload.queries if q.link_id == obj_link_id), None)
        if query_for_link and query_for_link.role:
            if (obj_role or "").lower() != query_for_link.role.lower():
                continue

        mime = (obj.mime_type or "").lower()
        mime_major = mime.split("/")[0] if "/" in mime else mime

        # Construct original file URL with checksum
        try:
            from config import settings as _settings
            base = _settings.BASE_URL.rstrip("/")
        except Exception:
            base = "https://api-storage.arkturian.com"
        file_url = f"{base}/uploads/storage/media/{obj.object_key}"
        if getattr(obj, "checksum", None):
            sep = "&" if "?" in file_url else "?"
            file_url = f"{file_url}{sep}v={obj.checksum}"

        # Detect HLS for videos
        hls_url = None
        try:
            path = generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id)
            basename = Path(obj.object_key).stem
            hls_dir_path = path.parent / basename
            master = hls_dir_path / "master.m3u8"
            if master.exists():
                hls_url = _hls_zugang.url_fuer(obj, build_hls_url(obj.tenant_id or tenant_id, basename))  # #6125
        except Exception:
            pass

        # Build item based on mime type
        if mime_major == "image":
            item = {
                "id": obj.id,
                "type": "image",
                "role": obj_role,
                "variants": {
                    "thumb": getattr(obj, "thumbnail_url", None),
                    "preview": getattr(obj, "webview_url", None) or getattr(obj, "thumbnail_url", None),
                    "print": file_url,
                },
                "width": getattr(obj, "width", None),
                "height": getattr(obj, "height", None),
                "aspect_ratio": (getattr(obj, "width", None) / getattr(obj, "height", None)) if (getattr(obj, "width", None) and getattr(obj, "height", None)) else None,
                "link_id": obj_link_id,
                "collection_id": getattr(obj, "collection_id", None),
                "alt": getattr(obj, "title", None),
                "original_filename": getattr(obj, "original_filename", None),
                "mime_type": mime,
                "file_size_bytes": getattr(obj, "file_size_bytes", None),
                "created_at": getattr(obj, "created_at", None).isoformat() if getattr(obj, "created_at", None) else None,
                "updated_at": getattr(obj, "updated_at", None).isoformat() if getattr(obj, "updated_at", None) else None,
            }
        elif mime_major == "video":
            item = {
                "id": obj.id,
                "type": "video",
                "role": obj_role,
                "video": {
                    "hls": hls_url,
                    "posterThumb": getattr(obj, "thumbnail_url", None),
                    "posterPreview": getattr(obj, "webview_url", None) or getattr(obj, "thumbnail_url", None),
                    "print": file_url,
                },
                "width": getattr(obj, "width", None),
                "height": getattr(obj, "height", None),
                "aspect_ratio": (getattr(obj, "width", None) / getattr(obj, "height", None)) if (getattr(obj, "width", None) and getattr(obj, "height", None)) else None,
                "duration": getattr(obj, "duration_seconds", None),
                "link_id": obj_link_id,
                "collection_id": getattr(obj, "collection_id", None),
                "alt": getattr(obj, "title", None),
                "original_filename": getattr(obj, "original_filename", None),
                "mime_type": mime,
                "file_size_bytes": getattr(obj, "file_size_bytes", None),
                "created_at": getattr(obj, "created_at", None).isoformat() if getattr(obj, "created_at", None) else None,
                "updated_at": getattr(obj, "updated_at", None).isoformat() if getattr(obj, "updated_at", None) else None,
            }
        else:
            item = {
                "id": obj.id,
                "type": mime_major or "other",
                "role": obj_role,
                "variants": {
                    "thumb": getattr(obj, "thumbnail_url", None),
                    "preview": getattr(obj, "webview_url", None) or getattr(obj, "thumbnail_url", None),
                    "print": file_url,
                },
                "link_id": obj_link_id,
                "collection_id": getattr(obj, "collection_id", None),
                "alt": getattr(obj, "title", None),
                "original_filename": getattr(obj, "original_filename", None),
                "mime_type": mime,
                "file_size_bytes": getattr(obj, "file_size_bytes", None),
                "created_at": getattr(obj, "created_at", None).isoformat() if getattr(obj, "created_at", None) else None,
                "updated_at": getattr(obj, "updated_at", None).isoformat() if getattr(obj, "updated_at", None) else None,
            }

        # Group by link_id - return first match per link_id for simplicity
        # In production, you might want to return all matches or implement more complex grouping
        if obj_link_id not in results_map:
            results_map[obj_link_id] = item

    return {"results": results_map}


# --- Reading encrypted objects (#3230) --------------------------------------
def _encrypted_read_allowed(obj, current_user, db, signed: bool) -> None:
    """Bytes of an encrypted object: owner, or a valid signed link (which is
    only minted for a scope the object is bound to). No operator bypass, no
    public default master — both would make 'encrypted' meaningless."""
    from storage import grant_restrict
    if signed:
        return
    if current_user is None:
        raise HTTPException(status_code=401, detail={"error": "authentication required", "code": "auth_required"})
    if getattr(current_user, "_storage_on_behalf_of", False):
        # #4515: X-On-Behalf-Of makes a service act AS the person, so the owner
        # check below would hand any is_service key the person's plaintext.
        # A service may store for her, never read back; she reads with her own
        # key or through a signed link (cloud-api falls back to one on 403).
        raise HTTPException(status_code=403, detail={
            "error": "encrypted objects are not served on behalf of a person; use a signed link",
            "code": "encrypted_on_behalf_denied"})
    if _is_public_default_master(current_user) or getattr(obj, "owner_user_id", None) != current_user.id:
        raise HTTPException(status_code=403, detail={"error": "This object is private", "code": "private_media"})
    if not _shared_owner_direct_ok(obj, current_user, db):
        raise HTTPException(status_code=403, detail={
            "error": "encrypted objects of a shared service account are read through a signed link",
            "code": "encrypted_shared_owner"})
    if not grant_restrict.allowed(obj, db):
        raise HTTPException(status_code=404, detail="Not found")


def _is_shared_identity(user_id, db) -> bool:
    """#3230: an account several services authenticate as — system@api and
    <tenant>@api machine accounts, or any target of a key's acts_as_email.
    Owning an object through such an account says nothing about WHICH
    service or agent asked. Unknown or failed lookups count as shared."""
    if user_id is None or db is None:
        return True
    try:
        from models import TenantAPIKey
        email = (db.query(User.email).filter(User.id == user_id).scalar() or "").strip().lower()
        if not email or email.endswith("@api"):
            return True
        return db.query(TenantAPIKey.api_key).filter(
            func.lower(TenantAPIKey.acts_as_email) == email).first() is not None
    except Exception:
        return True


def _gateway_reads_granted(obj, current_user, db) -> bool:
    """The MCP gateway, narrowed to one agent, reads the METADATA of an object
    bound to that agent although another account owns it (assets_download after
    a successful signature, Project Canvas uploads owned by project-uploader).

    Only a key flagged may_assert_scope, only with X-Grant-Scope-Restrict, and
    only with a media_grants row for exactly that scope. The bytes still go
    through a signed link."""
    scope = _grant_restrict.current_scope()
    if not scope or obj is None or current_user is None:
        return False
    if not bool(getattr(current_user, "_storage_may_assert_scope", False)):
        return False
    from models import MediaGrant
    if db.query(MediaGrant.id).filter(MediaGrant.object_id == obj.id,
                                      MediaGrant.scope == scope).first() is not None:
        return True
    # #4087: an upload of the agent's own tenant reads like a grant.
    return _grant_restrict.tenant_readable(obj, db)


def _shared_owner_direct_ok(obj, current_user, db) -> bool:
    """#3230: may the owner path (bytes or real name) serve this encrypted
    object to this caller? Always for a personal owner. For a shared service
    account only a key flagged may_assert_scope (the MCP gateway) narrowed to
    one agent by X-Grant-Scope-Restrict; the caller still needs that agent's
    grant (checked by grant_restrict.allowed). Everyone else — the other
    services acting as system@api and the master — goes through a signed link."""
    from storage import grant_restrict
    if not _is_shared_identity(getattr(obj, "owner_user_id", None), db):
        return True
    via = str(getattr(current_user, "_storage_auth_via", "") or "")
    return (via.startswith("service:")
            and bool(getattr(current_user, "_storage_may_assert_scope", False))
            and bool(grant_restrict.current_scope()))


def _serve_encrypted(obj, db, current_user, *, signed: bool, kid, exp, request, via: str,
                     variant=None, range_header=None, download=False, if_none_match=None,
                     transforms=None, head_only: bool = False):
    from storage import encrypted_io as _eio
    from storage.encryption import EncryptionError, unwrap_dek
    if request is not None and request.scope.get("storage_named_alias"):
        raise HTTPException(status_code=409, detail={
            "error": f"encrypted objects are served only under /storage/media/{obj.id}",
            "code": "encrypted_no_named_url"})
    if signed:
        _eio.check_signed_ttl(exp)
    _encrypted_read_allowed(obj, current_user, db, signed)
    _eio.reject_transforms(variant, transforms or {})
    path = generic_storage.encrypted_path_for_key(obj.object_key, obj.tenant_id or "arkturian")
    if not path.exists():
        raise HTTPException(status_code=404, detail={"error": "encrypted file missing", "code": "file_missing"})
    try:
        dek, rewrapped = unwrap_dek(obj)
        _eio.lazy_rewrap(db, obj, rewrapped)
        rng = _eio.parse_range(range_header, int(obj.plain_size or 0))
        disposition = content_disposition("attachment" if download else "inline",
                                          _eio.real_filename(obj, dek) or f"objekt-{obj.id}", obj.id)
        ip = None
        try:
            ip = request.headers.get("x-real-ip") or (request.client.host if request.client else None)
        except Exception:
            pass
        if not head_only:
            _eio.log_decrypt(db, obj, _eio.principal_of(current_user, signed, kid), via, ip, rng)
        return _eio.build_response(path=path, obj=obj, dek=dek, rng=rng, disposition=disposition,
                                   head_only=head_only, if_none_match=if_none_match)
    except EncryptionError as exc:
        raise _encryption_http_error(exc)


@router.head("/media/{object_id}")
def head_media_variant(
    object_id: int,
    request: Request,
    variant: Optional[str] = Query(None, description="thumbnail | medium | full"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """
    Lightweight HEAD handler so clients (e.g., Unity/AVFoundation) can probe media files.
    Unity's VideoPlayer sends a HEAD request before streaming; without this we return 405,
    which causes AVFoundation to believe the file is invalid/no video tracks.

    NOTE: In production this handler is usually shadowed by the HEAD intercept
    middleware in main.py (which adds X-HLS-URL etc.). Kept as fallback for
    cases where the middleware is bypassed (e.g. internal direct hits).
    """
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    # #5748. A request carrying signature parameters keeps the old order: the
    # middleware in main.py verifies them in production, this fallback does not.
    _qp = request.query_params
    _anonym_verbergen(obj, current_user,
                      signed=bool(_qp.get("exp") or _qp.get("kid") or _qp.get("sig") or _qp.get("s")))
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")

    # Safety gate — same policy as GET. 451 instead of 200 for blocked content.
    _check_quarantine(obj, current_user, db)
    _check_media_access(obj, current_user, db)
    if getattr(obj, "encrypted", False):
        return _serve_encrypted(obj, db, current_user, signed=False, kid=None, exp=None, request=None,
                                via="head", head_only=True)

    # Re-use original resolver so we report actual file details.
    # For HEAD it is enough to resolve the source path without heavy processing.
    src_path = _resolve_storage_object_path(obj, refresh=False)
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="Media file missing")

    media_type = (obj.mime_type or "application/octet-stream")
    headers = {
        "Content-Type": media_type,
        "Accept-Ranges": "bytes",
    }
    try:
        headers["Content-Length"] = str(src_path.stat().st_size)
    except Exception:
        pass

    # Starlette will strip the body for HEAD responses automatically.
    return Response(status_code=200, headers=headers)


# Danger-Level ≥ this triggers the public quarantine. Configurable so a tenant
# with stricter compliance can ship a tighter policy without redeploying.
QUARANTINE_DANGER_THRESHOLD = int(os.getenv("QUARANTINE_DANGER_THRESHOLD", "7"))

# Global opt-in: when true, NULL ai_safety_status also blocks public delivery
# (image/video only, to avoid bricking 3D models / audio / markup that
# intentionally skip the safety pipeline). Default false for backward
# compatibility with hosts that have a large legacy backfill of unanalyzed
# public assets (e.g. arkturian had ~7k images NULL before the redis-auth
# fix). Operators can enable per-host once their backfill is complete.
STRICT_PUBLIC_NULL_SAFETY = os.getenv("STRICT_PUBLIC_NULL_SAFETY", "false").lower() in ("1", "true", "yes")


def content_disposition(kind: str, original_filename, object_id) -> str:
    """RFC 6266 Content-Disposition with both filename forms.

    filename= is an ASCII fallback (everything outside [A-Za-z0-9._ -] becomes
    "_", which also removes quotes, backslashes and CR/LF), filename*= is the
    exact UTF-8 name percent-encoded per RFC 5987 with nothing left unescaped.
    Used by the GET route and the HEAD middleware so both answer identically.
    """
    import os as _os
    import re as _re
    from urllib.parse import quote as _quote
    raw = _os.path.basename(original_filename or f"file_{object_id}") or f"file_{object_id}"
    ascii_name = _re.sub(r"[^A-Za-z0-9._ -]", "_", raw).strip() or f"file_{object_id}"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{_quote(raw, safe='')}"


VISIBILITY_LEVELS = ("personal", "intern")


def _check_level_request(level: Optional[str], private: bool = False, encrypted: bool = False) -> Optional[str]:
    """#3329 (Alex 18.11.): private < personal (tenant) < intern (instance) <
    public. private_media and encrypted are stricter and one-way, so they
    take no level. Returns the normalised level or None."""
    if level is None or not str(level).strip():
        return None
    level = str(level).strip().lower()
    if level not in VISIBILITY_LEVELS:
        raise HTTPException(status_code=422, detail={
            "error": f"visibility_level must be one of {', '.join(VISIBILITY_LEVELS)}", "code": "invalid_visibility_level"})
    if private or encrypted:
        raise HTTPException(status_code=422, detail={
            "error": "visibility_level cannot be combined with private or encrypted", "code": "visibility_conflict"})
    return level


def _apply_level(db, obj, level: Optional[str]) -> None:
    """Give a just-stored object its level: never public, readable through
    cloud-api by everyone signed in to its tenant (personal) or to any
    tenant of this instance (intern)."""
    if not level or obj is None:
        return
    obj.visibility_level = level
    obj.is_public = False
    db.commit()
    db.refresh(obj)


def object_level(obj) -> Optional[str]:
    """The effective level: None for public, private_media and encrypted."""
    level = getattr(obj, "visibility_level", None)
    if level not in VISIBILITY_LEVELS or getattr(obj, "is_public", False) or getattr(obj, "encrypted", False):
        return None
    md = obj.metadata_json if isinstance(getattr(obj, "metadata_json", None), dict) else {}
    return None if md.get("private_media") else level


def _sammlung_leser(obj, current_user) -> bool:
    """#5611: the machine account of a theme reader or writer key, reading an
    object of its collection in its own tenant. Never an encrypted object."""
    if current_user is None or obj is None or getattr(obj, "encrypted", False):
        return False
    if getattr(current_user, "_storage_on_behalf_of", False):
        return False
    email = (getattr(current_user, "email", "") or "").lower()
    if not email.endswith("@api"):
        return False
    profile, _, tenant = email[: -len("@api")].partition(".")
    from storage import sammlungen
    collection = sammlungen.liest(profile)
    return (collection is not None and tenant != "" and getattr(obj, "collection_id", None) == collection
            and (getattr(obj, "tenant_id", None) or "").lower() == tenant)


def _check_media_access(obj, current_user, db=None) -> None:
    """Deny anonymous and foreign access to non-public objects.

    GET/HEAD /media/{id} served every object to anyone who knew the number, and
    the numbers are sequential. Issue #1645: passports and ID cards of a family,
    ingested through Telegram, were retrievable without any header. The route ran
    842 lines with exactly one access-shaped call in it — _check_quarantine —
    which inspects the AI safety verdict on the CONTENT, not the caller's right
    to see it. The correct check already existed 3000 lines up (the /embed route)
    and simply was not applied to the one route that hands out the bytes.

    is_public stays anonymous on purpose: this endpoint feeds thumbnails and
    embedded media across vod, 3DPresenter, content-app and Anna's site. Gating
    those would break real frontends. Measured before shipping: of the objects
    actually requested that day, none were non-public, so the gate costs nothing
    that anyone is using.

    Note _is_privileged_admin excludes tenant API keys — auth.py provisions them
    with trust_level="admin" and they ship inside public browser bundles, so
    "admin" from a key is not an identity worth trusting here.
    """
    if obj.is_public:
        return
    if current_user is None:
        raise HTTPException(status_code=403, detail="Access denied")
    if getattr(obj, "owner_user_id", None) == getattr(current_user, "id", None):
        return
    if _sammlung_leser(obj, current_user):  # #5611
        return
    if _is_privileged_admin(current_user, db):
        return
    raise HTTPException(status_code=403, detail="Access denied")


def _anonym_verbergen(obj, current_user, signed: bool = False) -> None:
    """#5748: without key and signature, nothing tells an existing hidden
    object from a missing number.

    The portal and the apps probe /storage/media/{id} with HEAD and fetch a
    signature only after a 403 (CloudV2, cloud-v2 medienSignatur.ts:254), so a
    hidden object must stay 403. Before, a missing, tombstoned or expired
    number answered 404, a non-public one 403 or 451 (pending safety): anyone
    could count which numbers are taken. Now every number that is not plainly
    public answers like a private one. Callers with a key keep the old,
    precise answers."""
    if current_user is not None or signed:
        return
    hidden = (obj is None or getattr(obj, "tombstoned_at", None) is not None or _ist_abgelaufen(obj)
              or not _grant_restrict.plainly_public(obj))
    if hidden:
        raise HTTPException(status_code=403, detail=ANONYM_VERBORGEN)


# Same body as the private_media answer of _check_presence_and_privacy.
ANONYM_VERBORGEN = {"error": "This object is private", "code": "private_media"}


def _is_public_default_master(current_user) -> bool:
    """True while the master key is still config.py's publicly known default.

    That value shipped in a browser bundle (2026-07-30) and is unset on this
    host's service environment (measured 2026-09-22, Issue #1960). Anyone can
    present it, so the system@api identity it maps to must not carry any
    privilege that would be dangerous in a stranger's hands. The restriction
    is tied to the risk condition: setting a real API_KEY lifts it by itself.
    """
    from storage.public_default import is_public_default
    return is_public_default(settings.API_KEY) and getattr(current_user, "email", None) == "system@api"


def _require_bulk_admin(current_user, db) -> None:
    """Gate for operations that destroy data across a whole tenant.

    Until 2026-09-22 these routes checked only trust_level == "admin". auth.py
    provisions EVERY tenant key's user with that flag, and tenant keys ship in
    public browser bundles — so any of them could wipe ANY tenant: verified by
    dry run, a koralmbahn key asking /admin/clean-tenant for tenant "oneal"
    passed the gate and was offered 1,853 objects to delete. Now: a real admin
    identity only (never a tenant key, never an impersonated principal — see
    _is_privileged_admin), and never the public default master. Measured before
    tightening: 0 calls to these routes in 14 days of access logs.
    """
    if not _is_privileged_admin(current_user, db) or _is_public_default_master(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")


def _is_privileged_admin(current_user, db) -> bool:
    """True only for a REAL admin identity — never for a tenant API key
    (Issue #799/#2282). Single source of truth lives in auth.py (#2911) so the
    tenancy/ and admin/ routers apply exactly the same rule."""
    from auth import is_privileged_admin
    return is_privileged_admin(current_user, db)


def media_repr_etag(obj, **repr_params) -> Optional[str]:
    """ETag for a media representation: content checksum + the parameters that
    change it.

    Shared by the GET handler and the HEAD middleware so the two can never
    disagree again — HEAD diverging from GET has now caused three separate
    false reports (missing Cache-Control, missing ETag, RFC 9110 says HEAD must
    answer like GET minus the body).
    """
    if not getattr(obj, "checksum", None):
        return None
    key = "|".join(str(repr_params.get(k)) for k in sorted(repr_params))
    return '"' + hashlib.md5(f"{obj.checksum}|{key}".encode()).hexdigest() + '"'


def _ist_abgelaufen(obj) -> bool:
    """expires_at liegt in der Vergangenheit (naiv = UTC, wie cleanup_expired)."""
    exp = getattr(obj, "expires_at", None)
    if exp is None:
        return False
    if getattr(exp, "tzinfo", None) is not None:
        exp = exp.astimezone(timezone.utc).replace(tzinfo=None)
    return exp < datetime.utcnow()


def _check_quarantine(obj, current_user: Optional[User], db: Optional[Session] = None,
                      signed: bool = False) -> None:
    """
    Block public delivery of an asset whose AI safety verdict is unsafe, failed,
    or still pending. Raises HTTPException(451 Unavailable For Legal Reasons)
    for non-owner, non-admin requesters. Returns silently if access is allowed.

    Bypass rules:
      - Admins (`trust_level == "admin"`) always pass.
      - Owners (`owner_user_id == current_user.id`) always pass — they need to
        be able to download / delete their own flagged content.
      - Anonymous and non-owner authenticated users get blocked.

    Trigger conditions (any one is enough):
      - `ai_safety_rating == "unsafe"` AND `ai_danger_potential >= threshold`
      - `is_public == True` AND `ai_safety_status` in {"pending", "processing",
        "failed"} — closes the upload→AI-completion race window and the
        AI-error fail-closed path.
      - `metadata_json.requires_safety_verdict == True` (per-object opt-in)
        AND `ai_safety_status != "completed"` — for callers that need
        strict-deny semantics (e.g. anonymous user submissions). NULL status
        blocks under this flag.
      - Global env `STRICT_PUBLIC_NULL_SAFETY=true` AND `is_public == True`
        AND `ai_safety_status is None` AND mime is image/* or video/* — opt-in
        host-wide enforcement once legacy NULLs have been backfilled. 3D
        models, audio, markup etc. that intentionally skip AI are unaffected
        because their mime doesn't match the image/video filter.

    Without either opt-in, NULL `ai_safety_status` (legacy objects, no AI ever
    queued) does NOT trip the gate — we don't retroactively block historical
    assets that pre-date the safety pipeline.
    """
    if obj is None:
        return
    _check_presence_and_privacy(obj, current_user, db, signed=signed)
    # Owner / admin bypass
    if current_user is not None:
        if _is_privileged_admin(current_user, db):
            return
        if getattr(obj, "owner_user_id", None) == current_user.id:
            return
    _check_safety_verdict(obj)


def _check_presence_and_privacy(obj, current_user: Optional[User], db: Optional[Session] = None,
                                signed: bool = False, metadata: bool = False) -> None:
    """Tombstone, expiry and private_media — the part of the gate every read
    path needs, not only the byte routes (#3029, Befund 104: /objects, HEAD,
    /public and the KG searches checked is_public alone)."""
    # Tombstoned (pending cascade-delete) → treated as gone for ALL callers. The
    # bytes survive so the saga can untombstone (compensate), but no serving path
    # delivers it. Admin management still works via /admin/storage/{id}/* which
    # query the DB directly and don't go through this gate.
    if getattr(obj, "tombstoned_at", None) is not None:
        raise HTTPException(status_code=404, detail={"error": "asset not found", "code": "tombstoned"})
    # Abgelaufen (expires_at) gilt ab sofort als weg, nicht erst nach dem
    # naechsten cleanup_expired-Lauf. Ohne den Lauf blieben "24-h-Kopien"
    # dauerhaft oeffentlich (P3 24.10.2026: Kontoauszuege seit 30.08. abrufbar).
    if _ist_abgelaufen(obj):
        raise HTTPException(status_code=404, detail={"error": "asset not found", "code": "expired"})
    # #3329 (c): suspected abuse — blocked for everyone but a real admin, the
    # owner and signed links included.
    if getattr(obj, "abuse_status", None) == "hit":
        if not (current_user is not None and _is_privileged_admin(current_user, db)
                and not _is_public_default_master(current_user)):
            raise HTTPException(status_code=451, detail={"error": "Content blocked pending review", "code": "abuse_blocked"})
    # Per-object opt-in privacy (Issue #420): metadata_json.private_media=true
    # closes the public-by-ID hole for genuinely confidential uploads without
    # changing the default contract the public frontends rely on. Only the
    # owner or an admin may fetch such an object via the media endpoints.
    _md_priv = getattr(obj, "metadata_json", None)
    if isinstance(_md_priv, dict) and _md_priv.get("private_media"):
        _is_admin = current_user is not None and getattr(current_user, "trust_level", None) == "admin"
        # A tenant API key auto-provisions its user with trust_level="admin"
        # (auth.py) — and such keys ship inside public browser bundles. They
        # must NOT inherit the admin bypass for confidential objects, or the
        # gate is void for anyone who reads a frontend's JS (Tschepp finding
        # 2026-07-30: the Tscheppa bundle key returned a private KPMG PDF).
        if _is_admin and db is not None and getattr(current_user, "api_key", None):
            try:
                if tenant_id_for_api_key(current_user.api_key, db):
                    _is_admin = False
            except Exception:
                _is_admin = False
        _is_owner = current_user is not None and (getattr(obj, "owner_user_id", None) == current_user.id
                                                  or _sammlung_leser(obj, current_user))  # #5611
        # As long as this deployment still runs the HARDCODED default master key
        # (the retired config.py fallback, #1960), that key is publicly known — it ships
        # inside browser bundles — and it authenticates as system@api, the owner
        # of nearly every object. Honouring owner/admin here would void the gate
        # for anyone who reads a frontend's JS (verified 2026-07-30). So while the
        # master key is the known default, the system@api identity gets NO bypass
        # for confidential objects. Setting a real API_KEY env var restores it
        # automatically — the restriction is tied to the actual risk condition.
        # metadata=True (GET /objects/{id}): the default master keeps owner
        # access to the METADATA of its own objects, as before #3029 — the MCP
        # gateway reads them right after signing (assets_download). Only the
        # bytes stay closed to it. Lifted by #3027's switch / the key rotation.
        if _is_public_default_master(current_user) and not metadata:
            _is_admin = False
            _is_owner = False
        # A valid signed link (POST /storage/sign) stands in for the owner:
        # it was only issued because the owner bound this object to the
        # scope (media_grants). It lifts THIS check only — the safety
        # verdict below still applies (Post 5235).
        if not (_is_admin or _is_owner or signed):
            raise HTTPException(
                status_code=403,
                detail={"error": "This object is private", "code": "private_media"},
            )
    # #3030: a request narrowed to one grant scope (MCP gateway, per agent)
    # sees non-public rows only when they are bound to that scope. A signed
    # link already proves that binding.
    if not signed and not _grant_restrict.allowed(obj, db):
        raise HTTPException(status_code=404, detail="Not found")


def _row_visible(obj, current_user: Optional[User], db: Optional[Session] = None) -> bool:
    """May this caller see this row in a listing or search result?
    Owner, public or operator — and never past tombstone, expiry or
    private_media (#3029)."""
    if obj is None:
        return False
    try:
        _check_presence_and_privacy(obj, current_user, db)
    except HTTPException:
        return False
    try:
        if not _tenant_wall.listable(obj, db):  # #4007: other tenants' rows stay out
            return False
    except Exception:
        return False
    if getattr(obj, "is_public", False):
        return True
    if current_user is None:
        return False
    try:
        return obj.owner_user_id == current_user.id or _is_privileged_admin(current_user, db)
    except Exception:
        return False  # fail closed (#2282)


def _check_safety_verdict(obj) -> None:
    danger = obj.ai_danger_potential or 0
    if obj.ai_safety_rating == "unsafe" and danger >= QUARANTINE_DANGER_THRESHOLD:
        raise HTTPException(
            status_code=451,
            detail={
                "error": "Content blocked by safety policy",
                "ai_safety_rating": obj.ai_safety_rating,
                "ai_danger_potential": danger,
                "code": "safety_blocked",
            },
        )

    # Public asset whose analysis is still IN PROGRESS → block briefly (race window
    # between upload and AI completion). NOTE: "failed" is deliberately NOT blocked
    # here. A `failed` status means the AI safety check could not RUN (backend 503/500,
    # timeout, concurrency-cap) — a transient *infrastructure* error, NOT a verdict that
    # the content is unsafe. Blocking public delivery on an infra error conflates
    # "couldn't check" with "unsafe" and permanently bricks legitimate content on a
    # passing AI hiccup. A genuine unsafe VERDICT is still caught above
    # (rating == "unsafe" + danger). Strict callers that need a hard verdict can still
    # force-block `failed` via metadata_json.requires_safety_verdict (below).
    if obj.is_public and obj.ai_safety_status in ("pending", "processing"):
        raise HTTPException(
            status_code=451,
            detail={
                "error": "Content unavailable: AI safety check in progress",
                "ai_safety_status": obj.ai_safety_status,
                "code": "safety_pending",
            },
        )

    # Per-object opt-in: caller marked the upload as requiring a verdict
    # before public delivery (anonymous user submissions, regulated content,
    # etc.). Anything other than 'completed' blocks — including NULL, which
    # closes the upload→pending-flag race window.
    requires_verdict = False
    md = getattr(obj, "metadata_json", None)
    if isinstance(md, dict):
        requires_verdict = bool(md.get("requires_safety_verdict"))
    if requires_verdict and obj.ai_safety_status != "completed":
        # "failed" is TERMINAL (retries exhausted, on_failure hook fired) —
        # give it a distinct code so pollers can stop waiting and surface the
        # error to the user instead of letting a TTL silently reap the asset
        # (guide-api photo-submission incident 2026-07-23: failed looked like
        # pending, submissions hung until the 1h TTL deleted the photos).
        _is_terminal_failure = obj.ai_safety_status == "failed"
        raise HTTPException(
            status_code=451,
            detail={
                "error": (
                    "Content unavailable: safety check failed permanently"
                    if _is_terminal_failure
                    else "Content unavailable: safety verdict required before public delivery"
                ),
                "ai_safety_status": obj.ai_safety_status or "missing",
                "ai_safety_error": (getattr(obj, "ai_safety_error", None) or None) if _is_terminal_failure else None,
                "code": "safety_failed" if _is_terminal_failure else "safety_required",
                "terminal": _is_terminal_failure,
            },
        )

    # Global opt-in: strict-deny NULL on public images/videos
    if (
        STRICT_PUBLIC_NULL_SAFETY
        and obj.is_public
        and obj.ai_safety_status is None
    ):
        mime = (obj.mime_type or "").lower()
        if mime.startswith("image/") or mime.startswith("video/"):
            raise HTTPException(
                status_code=451,
                detail={
                    "error": "Content unavailable: safety verdict missing",
                    "ai_safety_status": "missing",
                    "code": "safety_missing",
                },
            )


# In-memory cache of the 3D-API pipeline version (git SHA prefix), refreshed
# from {THREED_API_URL}/health at most once per _THREED_VERSION_TTL seconds and
# mixed into the GLB derivative cache token. A 3D-API redeploy bumps the version
# → storage's cached GLBs auto-invalidate (we never serve output from an old
# pipeline). Failure-safe: on any probe error we keep the last known value (or
# "unknown"), never blocking GLB serving.
_THREED_VERSION_CACHE = {"value": None, "fetched_at": 0.0}
_THREED_VERSION_TTL = 300  # seconds


def _get_threed_pipeline_version(threed_api_url: str) -> str:
    import time
    now = time.time()
    cached = _THREED_VERSION_CACHE
    if cached["value"] is not None and (now - cached["fetched_at"]) < _THREED_VERSION_TTL:
        return cached["value"]
    version = cached["value"] or "unknown"
    try:
        with httpx.Client(timeout=3.0) as client:
            resp = client.get(f"{threed_api_url}/health")
            if resp.status_code == 200:
                version = (resp.json().get("pipeline_version") or version)[:8]
    except Exception:
        pass  # keep prior/unknown — the version probe must never block serving
    cached["value"] = version
    cached["fetched_at"] = now
    return version


# GLB preset → concrete-param defaults. Kept here as the single source of truth
# shared by the GET handler and the HEAD middleware (main.py) so HEAD's
# X-Transcoded-Size is computed from the exact same cache key GET serves from.
_GLB_PRESET_DEFAULTS = {
    "web":     {"decimate": 0.0,  "texture_format": "webp", "texture_quality": 85, "texture_max_size": 2048, "mesh_compression": "meshopt", "output": "glb"},
    "mobile":  {"decimate": 0.5,  "texture_format": "webp", "texture_quality": 75, "texture_max_size": 1024, "mesh_compression": "meshopt", "output": "glb"},
    "preview": {"decimate": 0.85, "texture_format": "webp", "texture_quality": 60, "texture_max_size": 512,  "mesh_compression": "meshopt", "output": "glb"},
    # Art/sculpture viewing: keep the silhouette. Requested by AnnaSacher
    # 2026-08-12 to unify four consumers that each carried their own parameter
    # chain (website, kunstpfad knowledge items, Tschepp viewer, Tschepp AR).
    # Differs from "web" in decimate alone (0.99 vs 0.0 = keep-all) — that is
    # deliberate on their side and 3D-API has already warmed this exact
    # combination for 68 models.
    "sculpture": {"decimate": 0.99, "texture_format": "webp", "texture_quality": 85, "texture_max_size": 2048, "mesh_compression": "meshopt", "output": "glb"},
}


def _resolve_glb_params(decimate, texture_format, texture_quality, texture_max_size,
                        mesh_compression, output, preset) -> Dict[str, Any]:
    """Resolve GLB transform params, applying preset defaults for anything not
    explicitly supplied. Returns the concrete params that key the derivative cache.

    An unknown preset name is an ERROR, not a silent fallback. Until 2026-08-12
    a typo like ?preset=quatsch returned 200 with the untouched original — Tschepp
    ran a 25-minute batch against ?preset=/usr/bin/node without a single failure
    and had every reason to believe it was optimising. Fail loudly instead.
    """
    if preset and preset not in _GLB_PRESET_DEFAULTS:
        raise HTTPException(status_code=400, detail={
            "error": f"unknown preset '{preset}'",
            "code": "unknown_preset",
            "valid_presets": sorted(_GLB_PRESET_DEFAULTS.keys()),
        })
    d = _GLB_PRESET_DEFAULTS.get(preset or "", {})
    # decimate is a keep-ratio (fraction of triangles kept): 1.0 = keep all = no
    # decimation. 3D-API treats 0.0 as a legacy alias for 1.0 (keep all), so we
    # normalize 1.0 -> 0.0 here: byte-identical mesh, single canonical cache key
    # (no duplicate derivative between ?decimate=1.0 and the omit/default path).
    _decimate = decimate if decimate is not None else d.get("decimate", 0.0)
    if _decimate == 1.0:
        _decimate = 0.0
    return {
        "decimate":         _decimate,
        "texture_format":   (texture_format  if texture_format   is not None else d.get("texture_format", "webp")).lower(),
        "texture_quality":  texture_quality  if texture_quality  is not None else d.get("texture_quality", 85),
        "texture_max_size": texture_max_size if texture_max_size is not None else d.get("texture_max_size", 2048),
        "mesh_compression": (mesh_compression if mesh_compression is not None else d.get("mesh_compression", "none")).lower(),
        "output":           (output           if output           is not None else d.get("output", "glb")).lower(),
    }


def _glb_cache_path_for(obj, resolved: Dict[str, Any], pipeline_version: str) -> Path:
    """Deterministic GLB derivative cache path for resolved params + 3D-API
    pipeline version. Mirrors the GET handler's cache key exactly."""
    suffix_ext = "zip" if resolved["output"] == "zip" else "glb"
    cache_token_src = (
        f"{obj.checksum or 'nochk'}|{pipeline_version}|{resolved['decimate']}|"
        f"{resolved['texture_format']}|{resolved['texture_quality']}|"
        f"{resolved['texture_max_size']}|{resolved['mesh_compression']}|{resolved['output']}"
    )
    cache_token = hashlib.md5(cache_token_src.encode()).hexdigest()[:12]
    base_name = Path(obj.object_key).stem if obj.object_key else f"obj_{obj.id}"
    glb_cache_name = f"glb_{base_name}_{cache_token}.{suffix_ext}"
    return generic_storage.webview_dir / (obj.tenant_id or "arkturian") / glb_cache_name


@router.get("/media/{object_id}")
@_release_db_before_streaming
def get_media_variant(
    object_id: int,
    variant: Optional[str] = Query(None, description="thumbnail | medium | full"),
    display_for: Optional[str] = Query(None, description="e.g., figma-feed | web | print"),
    width: Optional[int] = Query(None, ge=1),
    height: Optional[int] = Query(None, ge=1),
    aspect_ratio: Optional[str] = Query(
        None,
        description="Optional canvas aspect ratio (e.g., '1:1' or '16:9') applied via letterboxing without stretching",
    ),
    format: Optional[str] = Query(None, description="Images/video-frame: jpg | png | webp. Audio (or a video's audio track): mp3 | m4a | aac | ogg | opus | wav | flac"),
    quality: Optional[int] = Query(None, ge=1, le=100),
    bitrate: Optional[str] = Query(None, description="Audio only: target bitrate for lossy formats, e.g. '192k' or '192000' (ignored for wav/flac)"),
    sample_rate: Optional[int] = Query(None, ge=8000, le=192000, description="Audio only: output sample rate in Hz, e.g. 44100"),
    channels: Optional[int] = Query(None, ge=1, le=2, description="Audio only: output channels (1=mono, 2=stereo)"),
    trim: Optional[bool] = Query(None, description="Set true to crop using stored trim bounds (if available)"),
    margin: Optional[str] = Query(None, description="Images: grow the canvas by a uniform margin around the image — pixels ('32') or percent of the longer edge ('10%'). Fill via bg_color; applied before aspect_ratio letterboxing"),
    bg_color: Optional[str] = Query(None, description="Images: hex fill color for margin + aspect_ratio padding, e.g. 'ffffff', '#f0f0f0', 'ffffff80' (with alpha). Default: transparent (png/webp) or white (jpg)"),
    refresh: bool = Query(False, description="When true, clears cached derivatives before rendering"),
    download: bool = Query(False, description="When true, serve with Content-Disposition: attachment so the browser downloads the file (named after its original filename) instead of rendering/playing it inline. Keyless for public objects."),
    # GLB / 3D model optimization params — forwarded to 3D-API /optimize/glb
    decimate: Optional[float] = Query(None, ge=0, le=1.0, description="GLB: Blender keep-ratio (fraction of triangles kept). 1.0 = keep all = no decimation (default); 0.5 = keep 50%; 0 = legacy alias for 1.0 (keep all)"),
    texture_format: Optional[str] = Query(None, description="GLB: webp | jpg | png"),
    texture_quality: Optional[int] = Query(None, ge=1, le=100, description="GLB: texture encoder quality 1..100"),
    texture_max_size: Optional[int] = Query(None, ge=0, description="GLB: max texture edge in px (0 = no downscale)"),
    mesh_compression: Optional[str] = Query(None, description="GLB: none | meshopt | draco"),
    output: Optional[str] = Query(None, description="GLB: glb | zip (re-bundled vs. split)"),
    preset: Optional[str] = Query(None, description="GLB: web | mobile | preview | sculpture (param shortcut; an unknown name is rejected with 400 and the valid list)"),
    v: Optional[str] = Query(None, description="Cache-busting checksum. When it matches the object's checksum the URL is content-addressed and the response may be cached immutably"),
    exp: Optional[int] = Query(None, description="Signed link (POST /storage/sign): expiry, unix seconds"),
    kid: Optional[str] = Query(None, description="Signed link: key id"),
    sig: Optional[str] = Query(None, description="Signed link: HMAC; opens this one object until exp, nothing else"),
    s: Optional[str] = Query(None, description="Signed link bound to a signer's session (7038/I3); closed once the session ended"),
    if_none_match: Optional[str] = Header(None, alias="If-None-Match"),
    range_header: Optional[str] = Header(None, alias="Range"),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
):
    """Serve an optimized media variant directly.

    Strategy:
    - If variant == thumbnail: serve existing thumbnail if present.
    - If variant == medium or display_for == figma-feed: serve or create a webview-sized derivative (~max 1920px), persist it, and return it.
    - If variant == full: stream original file.
    - width/height/format/quality can override defaults and will materialize a persistent derivative in webview dir.
    """
    # Import PIL.Image at function level (needed for image processing)
    from io import BytesIO
    from PIL import Image, ImageOps

    try:
        target_aspect_ratio_value = _parse_aspect_ratio_value(aspect_ratio)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid aspect_ratio: {exc}") from exc
    try:
        margin_spec_value = _parse_margin_value(margin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid margin: {exc}") from exc
    try:
        bg_rgba_value = _parse_bg_color_value(bg_color)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid bg_color: {exc}") from exc

    # Signed link (Post 5235): any of the three present means the caller
    # relies on it, so a wrong or expired one is a hard 403 rather than a
    # silent fall-back to the anonymous answer. Checked before the lookup,
    # so a wrong signature answers 403 whether the number exists or not.
    _signed = False
    if exp is not None or kid or sig or s:
        from storage import signing as _signing
        if not _signing.verify(object_id, exp, kid, sig, sitzung=s):
            raise HTTPException(status_code=403, detail={"error": "invalid or expired signature", "code": "invalid_signature"})
        if s:
            from storage import link_sitzung as _link_sitzung
            if _link_sitzung.beendet(db, s):
                raise HTTPException(status_code=403, detail={"error": "the session of this link has ended", "code": "sitzung_beendet"})
        _signed = True

    # Public endpoint - allow access to any storage object by globally unique ID
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    if obj is not None and _upstreams.is_upstream(obj) and obj.tombstoned_at is None:
        # #6448: taken out of its album. The number was public, so saying
        # "gone" tells nobody more than the page that embedded it did.
        if obj.reference_state == _upstreams.STATE_ENTZOGEN:
            raise HTTPException(status_code=410, detail={
                "error": "taken out of its album", "code": "upstream_entzogen"})
        if not _upstreams.objekt_datei(obj).is_file():
            raise HTTPException(status_code=503, headers={"Retry-After": "300"}, detail={
                "error": "the web version is not there yet", "code": "upstream_unavailable"})
    _anonym_verbergen(obj, current_user, signed=_signed)  # #5748

    if not obj:
        raise HTTPException(status_code=404, detail="Not found")

    # Safety gate (raises 451 if blocked, bypassed for owner/admin)
    _check_quarantine(obj, current_user, db, signed=_signed)
    if not _signed:
        _check_media_access(obj, current_user, db)
    # #3031: ?refresh=true drops every cached derivative and, for GLBs,
    # triggers a synchronous 3D-API run of up to 300 s. The signature binds
    # only id:exp:kid, so any public or signed link could force that. Only the
    # owner or a real operator (never the public default master) may refresh;
    # for everyone else the flag is ignored. 0 such calls in 14 days of logs.
    if refresh:
        _may_refresh = (
            not _signed and current_user is not None and not _is_public_default_master(current_user)
            and (getattr(obj, "owner_user_id", None) == current_user.id or _is_privileged_admin(current_user, db))
        )
        if not _may_refresh:
            refresh = False

    # Reference (#4561, OpenCloud #2810): a changed file gets a new checksum (so
    # a new ETag) and fresh derivatives, one renamed or moved inside its Drive
    # view is followed by its OpenCloud id (#6443), a vanished one answers 410
    # instead of a bare 404. Never marks missing here, never deletes.
    if _references.is_path_reference(obj):
        _ref = _references.check(obj, db, resolve=_reference_path_at_read)
        if _ref.unreadable:
            raise HTTPException(status_code=503, detail={
                "error": "referenced file is not readable for storage", "code": "reference_unreadable"})
        if _ref.root_unavailable:
            raise HTTPException(status_code=503, detail={
                "error": "the folder of the referenced file is not available (not mounted?)",
                "code": "reference_root_unavailable"})
        if _ref.missing:
            raise HTTPException(status_code=410, detail={
                "error": "referenced file is missing", "code": "reference_missing"})
        _references.renew_hls_if_changed(obj, _ref)  # Projekt 67 / I7: new bytes, new HLS

    if getattr(obj, "encrypted", False):
        return _serve_encrypted(
            obj, db, current_user, signed=_signed, kid=kid, exp=exp, request=request, via="media",
            variant=variant, range_header=range_header, download=download, if_none_match=if_none_match,
            transforms=dict(display_for=display_for, width=width, height=height, aspect_ratio=aspect_ratio,
                            format=format, quality=quality, bitrate=bitrate, sample_rate=sample_rate,
                            channels=channels, trim=trim, margin=margin, bg_color=bg_color, decimate=decimate,
                            texture_format=texture_format, texture_quality=texture_quality,
                            texture_max_size=texture_max_size, mesh_compression=mesh_compression,
                            output=output, preset=preset))

    media_type_current = (obj.mime_type or "application/octet-stream")
    mime = media_type_current.lower()

    # Audio-format params (?format=mp3|wav|...) only make sense for an audio object
    # or a video's audio track. Reject early with 415 for anything else — image,
    # pdf, glb, json — so a nonsensical ?format=mp3 on a picture fails honestly
    # instead of silently falling through to the image pipeline (which would return
    # a webp). Images never enter the non-image block below, so this guard must live
    # here, before the type-specific branches. Positive audio/video handling happens
    # in the non-image block further down.
    if (format or "").lower() in _AUDIO_FORMAT_SPEC and not (
        mime.startswith("audio/") or mime.startswith("video/")
    ):
        raise HTTPException(
            status_code=415,
            detail=(
                f"Audio format {format!r} was requested but object {object_id} is "
                f"{mime!r}, not an audio or video source."
            ),
        )

    # Build extra headers for downstream consumers (HLS-aware frontends, etc.).
    # CORSMiddleware exposes these via Access-Control-Expose-Headers (see main.py).
    # Content-Disposition always carries the object's real name (RFC 6266):
    # an ASCII-sanitized filename= as legacy fallback plus an RFC 5987
    # filename*= in UTF-8, so "Angebot für Müller.docx" survives. `inline`
    # by default (render/play in place), `attachment` with ?download=1 to force
    # "Save As". Until 2026-09-25 the inline answer carried no name at all, so
    # the CloudV2 portal could only label an attachment "Datei 126248 · Word"
    # (requested by Alex via CloudV2). The name is not new information for a
    # caller who may read the bytes: /storage/objects/{id} already returns
    # original_filename under the same access rules.
    _disposition = content_disposition(
        "attachment" if download else "inline", obj.original_filename, object_id
    )
    _media_extra_headers: Dict[str, str] = {"Content-Disposition": _disposition}

    # Caching. Media responses carried an ETag but no Cache-Control, and the
    # conditional request did not work either (measured 2026-08-05: GET with
    # If-None-Match returned 200 and the full 732 KB, not 304). Every replay of
    # a clip therefore re-downloaded it — expensive for visitors on a weak
    # mobile link (Tscheppaschlucht avatar: 10 clips, 0.6-2.4 MB, reloaded on
    # every role change).
    #
    # How long we may promise depends on whether the URL identifies the bytes:
    #   ?v=<checksum> present  -> content-addressed: a replaced source yields a
    #                             different URL, so the response is genuinely
    #                             immutable and may be cached for a year.
    #   no ?v=                 -> the id alone can serve new bytes after a
    #                             replace-image, so only a short max-age plus
    #                             revalidation is honest.
    #
    # Private objects (is_public=0 or private_media) are the exception: only
    # the owner, an On-Behalf principal or a real admin gets past
    # _check_media_access, and the answer depends on WHO asked, not only on the
    # URL. "public" let any cache keyed by URL — a device HTTP cache in a
    # native client, a proxy — hand account A's bytes to account B after a
    # logout (measured 2026-09-23: public, max-age=3600, Vary: Origin only).
    # Such responses must never be stored anywhere.
    _md_cache = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
    _private_repr = (not obj.is_public) or bool(_md_cache.get("private_media"))

    def _media_cache_control(public_value: str) -> str:
        return "private, no-store" if _private_repr else public_value

    _v_param = (v or "").strip()
    if _v_param and obj.checksum and _v_param == obj.checksum:
        _media_extra_headers["Cache-Control"] = _media_cache_control("public, max-age=31536000, immutable")
    else:
        # #6443: a web page file deleted in the Drive must leave browsers soon too.
        _max_age = _webseiten.CACHE_SEKUNDEN if _webseiten.ist_webseite(obj) else 3600
        _media_extra_headers["Cache-Control"] = _media_cache_control(f"public, max-age={_max_age}")

    # Conditional requests. Starlette's FileResponse sets an ETag but never
    # evaluates If-None-Match, so a revalidating client got 200 plus the full
    # payload — a 1.9 MB clip re-downloaded after its max-age expired, although
    # nothing had changed (Tscheppaschlucht measurement 2026-08-05). Build the
    # tag from the CONTENT checksum plus every parameter that changes the
    # representation: a thumbnail request must not be answered 304 because the
    # original is unchanged.
    _etag = media_repr_etag(
        obj, variant=variant, display_for=display_for, width=width, height=height,
        format=format, quality=quality, aspect_ratio=aspect_ratio, trim=trim,
        margin=margin, bg_color=bg_color, download=download, decimate=decimate,
        texture_format=texture_format, texture_quality=texture_quality,
        texture_max_size=texture_max_size, mesh_compression=mesh_compression,
        output=output, preset=preset, bitrate=bitrate, sample_rate=sample_rate,
        channels=channels,
    )
    if _etag:
        _media_extra_headers["ETag"] = _etag
        _inm = (if_none_match or "").strip()
        if _inm and _etag in [t.strip() for t in _inm.split(",")]:
            return Response(status_code=304, headers=_media_extra_headers)

    if obj.mime_type:
        _media_extra_headers["X-Mime-Type"] = obj.mime_type
    if obj.transcoding_status:
        _media_extra_headers["X-Transcoding-Status"] = obj.transcoding_status
    # #6125: a private object gets the signed HLS path (4 h, bound to the
    # link's session) — owner, grant or signed link alike; never the lasting
    # unsigned one (#3029).
    if obj.hls_url and obj.transcoding_status == "completed":
        _hls_x = _hls_zugang.url_fuer(obj, obj.hls_url, sitzung=s if _signed else None)
        if _hls_x:
            _media_extra_headers["X-HLS-URL"] = _hls_x


    # Resolve file path (handles both local and external URIs)
    src_path = _resolve_storage_object_path(obj, refresh=refresh)

    # PDFs: the PNG preview of page 1 only when an image representation is
    # actually asked for (thumbnail/medium, an image format, a size). A bare
    # link, ?variant=full, ?format=original or ?download=1 serves the original
    # PDF. Until 2026-11-11 every request got the PNG, so file_url, share_url
    # and signed links handed out an image with a .pdf name, and the sha256
    # from assets_download never matched (issue #2724).
    if mime == "application/pdf" and not _pdf_preview_requested(
        variant=variant, format=format, width=width, height=height,
        aspect_ratio=aspect_ratio, trim=trim, download=download,
    ):
        return FileResponse(src_path, media_type="application/pdf", headers=_media_extra_headers)

    if mime == "application/pdf":
        if not PDF_RENDER_AVAILABLE:
            return FileResponse(src_path, media_type=media_type_current, headers=_media_extra_headers)
        try:
            preview_path = _ensure_pdf_preview(
                obj,
                src_path,
                width=width,
                height=height,
                refresh=refresh,
            )
            src_path = preview_path
            mime = "image/png"
            media_type_current = "image/png"
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Failed to render PDF preview: {exc}")

    context_meta = obj.ai_context_metadata or {}
    stored_trim = None
    if isinstance(context_meta, dict):
        stored_trim = context_meta.get("trim_bounds")

    # === GLB / 3D MODEL HANDLING ===
    # Detect 3D model by MIME or filename suffix. Binary GLBs are frequently
    # stored with a generic mime (application/octet-stream) and sometimes
    # without a .glb suffix, so for those generic types additionally sniff the
    # glTF magic bytes ("glTF" = 0x46546C67). Without this, such objects fall
    # through to the plain FileResponse below and the raw original is served
    # with the transform params silently ignored (the "28 MB broken blob"
    # symptom reported from the AR frontend).
    fname_lower = (obj.original_filename or "").lower()
    is_glb_model = (
        mime in {"model/gltf-binary", "model/gltf+json"}
        or fname_lower.endswith((".glb", ".gltf"))
    )
    if not is_glb_model and mime in {"application/octet-stream", "", "application/x-3ds"}:
        try:
            with open(src_path, "rb") as _glb_probe:
                is_glb_model = _glb_probe.read(4) == b"glTF"
        except Exception:
            is_glb_model = False

    # If GLB-specific transform params were supplied but this object is not a
    # GLB, fail explicitly (415) instead of silently serving the untransformed
    # original — which reaches the caller as a corrupt/oversized download.
    glb_params_supplied = any([
        decimate is not None,
        texture_format is not None,
        texture_quality is not None,
        texture_max_size is not None,
        mesh_compression is not None,
        output is not None,
        preset is not None,
    ])
    if glb_params_supplied and not is_glb_model:
        raise HTTPException(
            status_code=415,
            detail=(
                "3D/GLB transform parameters were supplied but object "
                f"{object_id} is not a recognized glTF/GLB model "
                f"(mime={mime!r}, filename={obj.original_filename!r})."
            ),
        )

    if is_glb_model:
        glb_transform_requested = any([
            decimate is not None,
            texture_format is not None,
            texture_quality is not None,
            texture_max_size is not None,
            mesh_compression is not None,
            output is not None,
            preset is not None,
        ])

        if not glb_transform_requested:
            # No transform requested → serve original
            return FileResponse(src_path, media_type="model/gltf-binary", headers=_media_extra_headers)

        # Resolve preset → concrete params via the shared helper (also used by
        # the HEAD middleware so HEAD's X-Transcoded-Size matches GET's output).
        resolved = _resolve_glb_params(
            decimate, texture_format, texture_quality,
            texture_max_size, mesh_compression, output, preset,
        )
        glb_decimate         = resolved["decimate"]
        glb_texture_format   = resolved["texture_format"]
        glb_texture_quality  = resolved["texture_quality"]
        glb_texture_max_size = resolved["texture_max_size"]
        glb_mesh_compression = resolved["mesh_compression"]
        glb_output           = resolved["output"]

        if glb_texture_format not in {"webp", "jpg", "jpeg", "png"}:
            raise HTTPException(status_code=400, detail="texture_format must be webp, jpg, or png")
        if glb_mesh_compression not in {"none", "meshopt", "draco"}:
            raise HTTPException(status_code=400, detail="mesh_compression must be none, meshopt, or draco")
        if glb_output not in {"glb", "zip"}:
            raise HTTPException(status_code=400, detail="output must be glb or zip")

        # Local cache: keyed by checksum + 3D-API pipeline version + params →
        # auto-invalidated when the file is updated OR the 3D-API pipeline is
        # redeployed (so we never serve a GLB produced by an old pipeline).
        threed_api_url = os.getenv("THREED_API_URL", "http://127.0.0.1:8065")
        threed_pipeline_version = _get_threed_pipeline_version(threed_api_url)
        glb_cache_path = _glb_cache_path_for(obj, resolved, threed_pipeline_version)

        if refresh and glb_cache_path.exists():
            glb_cache_path.unlink(missing_ok=True)

        media_type_glb = "application/zip" if glb_output == "zip" else "model/gltf-binary"

        if _cache.ready(glb_cache_path):
            # Derivative is content-addressed server-side (checksum+pipeline+params)
            # but the URL itself is NOT immutable (source may be replaced), so a
            # moderate max-age + the existing ETag revalidation is the safe cache
            # contract for browsers/CDNs (requested by CHAP2/Alex for the 67
            # pre-warmed Flora/Fauna GLBs, 2026-07-22).
            _media_extra_headers["Cache-Control"] = _media_cache_control("public, max-age=86400")
            return FileResponse(glb_cache_path, media_type=media_type_glb, headers=_media_extra_headers)

        # Forward to 3D-API via multipart upload (portable across storage instances).
        # threed_api_url resolved above for the pipeline-version cache key.
        try:
            with open(src_path, "rb") as glb_f:
                glb_bytes = glb_f.read()
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read GLB source: {e}")

        params_payload = {
            "decimate": glb_decimate,
            "texture_format": glb_texture_format,
            "texture_quality": glb_texture_quality,
            "texture_max_size": glb_texture_max_size,
            "mesh_compression": glb_mesh_compression,
            "output": glb_output,
            # Propagate the caller's refresh down to the 3D-API so ?refresh=true
            # busts BOTH caches. Without this, refresh only clears the local
            # storage cache and the 3D-API happily returns its own stale entry
            # (the cause of the post-fix "still 14.97 MB" for preset=mobile).
            "refresh": refresh,
        }
        # #3406: since #3040 the 3D-API only converts with a key from its
        # UPLOAD_API_KEYS. Storage's own key comes from THREED_API_KEY.
        threed_api_key = os.getenv("THREED_API_KEY", "").strip()
        threed_headers = {"X-API-KEY": threed_api_key} if threed_api_key else {}
        try:
            with httpx.Client(timeout=300.0) as client:
                resp = client.post(
                    f"{threed_api_url}/optimize/glb",
                    params=params_payload,
                    headers=threed_headers,
                    files={"file": (obj.original_filename or "model.glb", glb_bytes, "model/gltf-binary")},
                )
        except httpx.ConnectError as exc:
            raise HTTPException(status_code=503, detail=f"3D-API unreachable: {exc}")
        except httpx.TimeoutException:
            raise HTTPException(status_code=504, detail="3D-API timeout during GLB optimization")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"3D-API call failed: {exc}")

        if resp.status_code != 200:
            try:
                detail = resp.json().get("detail", resp.text[:200])
            except Exception:
                detail = resp.text[:200]
            raise HTTPException(status_code=resp.status_code, detail=f"3D-API: {detail}")

        try:
            with _cache.atomic_target(glb_cache_path) as tmp:
                tmp.write_bytes(resp.content)
        except OSError as exc:  # best-effort cache write — still serve the response
            print(f"⚠️ glb cache write failed {glb_cache_path.name}: {exc}", flush=True)

        _media_extra_headers["Cache-Control"] = _media_cache_control("public, max-age=86400")
        return Response(content=resp.content, media_type=media_type_glb, headers=_media_extra_headers)

    if not mime.startswith("image/"):
        # === AUDIO TRANSCODE ===
        # ?format=<mp3|m4a|aac|ogg|opus|wav|flac> re-encodes an audio object — or
        # the audio track of a video — to the requested container via ffmpeg. This
        # is the audio analogue of image ?format=jpg. Without an audio format param
        # audio is served raw below (backwards compatible). Image formats (jpg/png/
        # webp) are NOT in _AUDIO_FORMAT_SPEC, so a video ?format=jpg still routes to
        # frame extraction — the two never collide.
        audio_fmt = (format or "").lower()
        audio_spec = _AUDIO_FORMAT_SPEC.get(audio_fmt)
        if audio_spec:
            import re as _re

            # Non-audio/video sources were already rejected (415) upstream, so here
            # the object is guaranteed to be audio or video.
            is_audio_src = mime.startswith("audio/")

            # Validate optional encode params. subprocess uses list-args (no shell),
            # so this is for clean 400s rather than injection defence.
            norm_bitrate = None
            if bitrate:
                norm_bitrate = bitrate.strip().lower()
                if not _re.fullmatch(r"\d{2,7}k?", norm_bitrate):
                    raise HTTPException(
                        status_code=400,
                        detail="bitrate must look like '192k' or '192000'",
                    )

            codec, ext, mime_out, is_lossy = audio_spec

            # Short-circuit: source already IS the requested container and no
            # re-encode knobs supplied → serve raw (no needless ffmpeg pass).
            src_ext = Path(obj.original_filename or "").suffix.lower().lstrip(".")
            if is_audio_src and src_ext == ext and not any([norm_bitrate, sample_rate, channels]):
                return FileResponse(src_path, media_type=media_type_current, headers=_media_extra_headers)

            cache_path, mime_out, ext = _audio_cache_path_for(
                obj, audio_fmt,
                bitrate=norm_bitrate, sample_rate=sample_rate, channels=channels,
            )

            if not refresh and _cache.ready(cache_path):
                return FileResponse(cache_path, media_type=mime_out, headers=_media_extra_headers)
            if refresh:
                cache_path.unlink(missing_ok=True)

            try:
                _transcode_audio(
                    src_path,
                    audio_spec,
                    bitrate=norm_bitrate,
                    sample_rate=sample_rate,
                    channels=channels,
                    cache_path=cache_path,
                )
                return FileResponse(cache_path, media_type=mime_out, headers=_media_extra_headers)
            except RuntimeError as exc:
                # Concurrency cap → fall back to raw (like the frame path, OOM guard).
                # Genuine encode failure → surface 500 so it is never a silent no-op.
                if "concurrency limit" in str(exc):
                    print(f"⚠️ Audio transcode concurrency cap for object {object_id}; serving raw")
                    return FileResponse(src_path, media_type=media_type_current, headers=_media_extra_headers)
                print(f"⚠️ Audio transcode failed for object {object_id}: {exc}")
                raise HTTPException(status_code=500, detail=f"Audio transcode failed: {exc}")

        # Handle video frame extraction if image format is requested OR variant=thumbnail
        should_extract_frame = mime.startswith("video/") and (
            (format and format.lower() in ["jpg", "jpeg", "png", "webp"]) or
            variant == "thumbnail"
        )

        if should_extract_frame:
            # Determine cache path for video frame derivative
            target_format = format.lower() if format else "jpg"
            target_width = width or (320 if variant == "thumbnail" else 1920)
            q = quality or 85
            suffix = "jpg" if target_format in ["jpg", "jpeg"] else target_format

            # Build cache filename: vidframe_{object_id}_{width}_q{quality}.{format}
            cache_name = f"vidframe_{object_id}_{target_width}_q{q}.{suffix}"
            cache_path = generic_storage.webview_dir / (obj.tenant_id or "arkturian") / cache_name

            # Check if cached frame exists (skip ffmpeg if so)
            if not refresh and _cache.ready(cache_path):
                media_type_map = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
                return FileResponse(cache_path, media_type=media_type_map.get(suffix, "image/jpeg"), headers=_media_extra_headers)

            acquired = _FFMPEG_FRAME_SEM.acquire(timeout=_FFMPEG_FRAME_WAIT)
            try:
                if not acquired:
                    # Too many concurrent ffmpeg frame-extractions in flight —
                    # fall through to serving the original instead of piling on
                    # memory (OOM guard, 2026-06-04).
                    raise RuntimeError("ffmpeg frame-extraction concurrency limit reached")
                # Extract frame from middle of video
                import subprocess

                # Get video duration to find middle timestamp
                probe_cmd = [
                    "ffprobe", "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(src_path)
                ]
                result = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=10)
                duration = float(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else 0
                timestamp = max(duration / 2, 0)  # Middle of video

                # Extract frame using ffmpeg - output directly to JPEG for speed.
                # #5290: build beside the target, move into place when finished.
                save_format = "JPEG" if suffix in ["jpg", "jpeg"] else suffix.upper()
                with _cache.atomic_target(cache_path) as tmp:
                    ffmpeg_cmd = [
                        "ffmpeg", "-nostdin", "-threads", "1", "-y",
                        "-ss", str(timestamp), "-i", str(src_path),
                        "-an", "-vframes", "1", "-q:v", "2", str(tmp)
                    ]
                    frame_result = subprocess.run(ffmpeg_cmd, capture_output=True, timeout=60)
                    if frame_result.returncode != 0 or not tmp.exists():
                        raise RuntimeError(f"ffmpeg frame extraction failed (rc={frame_result.returncode})")
                    with Image.open(tmp) as img:
                        img.load()
                        w, h = img.size
                        if target_width and w > target_width:
                            new_h = int(h * (target_width / w))
                            if img.mode in ('P', 'PA'):
                                img = img.convert('RGBA')
                            img = img.resize((target_width, new_h), Image.Resampling.LANCZOS)
                        # Save with requested format/quality
                        if save_format == "JPEG" and img.mode in {"RGBA", "LA", "P"}:
                            img = img.convert("RGB")
                        save_kwargs = {"quality": q, "optimize": True} if save_format == "JPEG" else {"quality": q}
                        img.save(tmp, format=save_format, **save_kwargs)

                media_type_map = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
                return FileResponse(cache_path, media_type=media_type_map.get(save_format, "image/jpeg"), headers=_media_extra_headers)
            except Exception as e:
                print(f"⚠️ Failed to extract video frame for object {object_id}: {e}")
                # Fall through to return original video
            finally:
                if acquired:
                    _FFMPEG_FRAME_SEM.release()

        return FileResponse(src_path, media_type=media_type_current, headers=_media_extra_headers)

    # Compute source paths
    # Try local file first
    # (src_path already resolved above)

    # Auto-generate trim bounds when explicitly requested or default-enabled but missing
    trim_param_supplied = trim is not None
    trim_requested = bool(trim) if trim_param_supplied else False
    default_trim_enabled = bool(context_meta.get("trim_delivery_default")) if isinstance(context_meta, dict) else False

    if (trim_requested or default_trim_enabled) and (not stored_trim or not stored_trim.get("normalized")):
        try:
            generated_meta = _generate_trim_metadata_from_image(src_path)
            if generated_meta:
                if not isinstance(context_meta, dict):
                    context_meta = {}
                context_meta = dict(context_meta)
                context_meta["trim_bounds"] = generated_meta
                db.query(StorageObject).filter(StorageObject.id == object_id).update(
                    {"ai_context_metadata": context_meta}, synchronize_session=False
                )
                db.commit()
                obj.ai_context_metadata = context_meta
                stored_trim = generated_meta
                print(f"✅ Generated trim bounds for object {object_id}")
        except Exception as exc:
            db.rollback()
            print(f"⚠️ Failed to generate trim bounds for object {object_id}: {exc}")
        finally:
            context_meta = obj.ai_context_metadata or {}

    # DEPRECATED: Pre-generated thumbnails are no longer used
    # All thumbnails are now generated on-demand via the image processing pipeline below
    # Keeping this for backwards compatibility with old thumbnail files (if they still exist)
    thumb_path = None
    if obj.object_key:
        # Check if old pre-generated thumbnail exists (backwards compatibility only)
        old_thumb_filename = f"thumb_{Path(obj.object_key).stem}.jpg"
        old_thumb_path = generic_storage.thumbnails_dir / obj.tenant_id / old_thumb_filename
        if old_thumb_path.exists():
            thumb_path = old_thumb_path

    def serve_trimmed_image(
        source_path: Path,
        target_format_value: str,
        quality_value: int,
        target_max_edge: Optional[int],
        requested_width: Optional[int],
        requested_height: Optional[int],
        base_media_type: str,
        target_aspect_ratio: Optional[float],
        cache_path: Optional[Path] = None,
    ) -> Response:
        if not stored_trim or not stored_trim.get("applied"):
            return FileResponse(
                source_path,
                media_type=base_media_type,
                headers=_media_extra_headers,
            )

        # Serve from cache if available (#5290: only a finished, non-empty file)
        if cache_path and _cache.ready(cache_path):
            media_type_map = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
            return FileResponse(
                cache_path,
                media_type=media_type_map.get(target_format_value, "image/png"),
                headers=_media_extra_headers,
            )

        buffer = BytesIO()
        with Image.open(source_path) as base_img:
            base_img = ImageOps.exif_transpose(base_img)
            # Convert palette to RGBA BEFORE any crop/resize for maximum quality
            if base_img.mode in ('P', 'PA'):
                base_img = base_img.convert('RGBA')

            base_width, base_height = base_img.size
            normalized = stored_trim.get("normalized") or [0.0, 0.0, 1.0, 1.0]
            if len(normalized) != 4:
                normalized = [0.0, 0.0, 1.0, 1.0]
            x1 = int(normalized[0] * base_width)
            y1 = int(normalized[1] * base_height)
            x2 = int(normalized[2] * base_width)
            y2 = int(normalized[3] * base_height)
            x1 = max(0, min(x1, base_width - 1))
            y1 = max(0, min(y1, base_height - 1))
            x2 = max(x1 + 1, min(x2, base_width))
            y2 = max(y1 + 1, min(y2, base_height))

            img = base_img.crop((x1, y1, x2, y2))
            w, h = img.size

            if requested_width and requested_height:
                if target_aspect_ratio:
                    source_ratio = (w / float(h)) if h else 1.0
                    bounding_ratio = requested_width / float(requested_height)
                    if source_ratio >= bounding_ratio:
                        target_w = requested_width
                        target_h = max(int(round(requested_width / max(source_ratio, 1e-9))), 1)
                    else:
                        target_h = requested_height
                        target_w = max(int(round(requested_height * source_ratio)), 1)
                else:
                    target_w, target_h = requested_width, requested_height
            elif target_max_edge:
                if w >= h:
                    target_w = min(target_max_edge, w)
                    target_h = int(h * (target_w / float(w))) if w else h
                else:
                    target_h = min(target_max_edge, h)
                    target_w = int(w * (target_h / float(h))) if h else w
            else:
                target_w, target_h = w, h

            if target_w > 0 and target_h > 0 and (target_w != w or target_h != h):
                # Convert palette/indexed images to RGBA before resize for quality
                if img.mode in ('P', 'PA'):
                    img = img.convert('RGBA')
                img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

            img = _apply_margin(img, margin_spec_value, target_format_value, bg_rgba_value)
            img = _apply_letterbox_aspect_ratio(img, target_aspect_ratio, target_format_value, bg_rgba_value)

            save_format = {
                "jpg": "JPEG",
                "jpeg": "JPEG",
                "png": "PNG",
                "webp": "WEBP",
            }.get(target_format_value, "PNG")

            media_type_map = {
                "JPEG": "image/jpeg",
                "PNG": "image/png",
                "WEBP": "image/webp",
            }
            media_type = media_type_map.get(save_format, "image/png")

            save_kwargs: Dict[str, Any] = {}
            if save_format == "JPEG":
                if img.mode in {"RGBA", "LA", "P"}:
                    img = img.convert("RGB")
                save_kwargs = {"quality": quality_value, "optimize": True}
            elif save_format == "WEBP":
                save_kwargs = {"quality": quality_value, "method": 6}

            img.save(buffer, format=save_format, **save_kwargs)

        buffer.seek(0)
        content = buffer.getvalue()

        # Cache the trimmed result for next time
        if cache_path:
            try:
                with _cache.atomic_target(cache_path) as tmp:
                    tmp.write_bytes(content)
            except OSError as exc:  # the answer is built already; only the cache copy failed
                print(f"⚠️ trim cache write failed {cache_path.name}: {exc}", flush=True)

        return Response(content=content, media_type=media_type, headers=_media_extra_headers)

    def _serve_oriented_original(_src):
        """Serve the image original, but bake in EXIF orientation first if it
        carries a non-trivial one. Many consumers (canvas / WebGL / AR / native
        map views) ignore the EXIF orientation tag and would render the image
        rotated — normalising on the server means no consumer has to handle it.
        Images without an orientation tag are served byte-exact (no re-encode)."""
        try:
            with Image.open(_src) as _im:
                _orient = _im.getexif().get(0x0112)  # 274 = Orientation
                if _orient in (None, 0, 1):
                    return FileResponse(_src, media_type=media_type_current, headers=_media_extra_headers)
                _cache_dir = generic_storage.webview_dir / (obj.tenant_id or "_")
                _cache_dir.mkdir(parents=True, exist_ok=True)
                _oriented = _cache_dir / f"oriented_{object_id}.jpg"
                if refresh and _oriented.exists():
                    try:
                        _oriented.unlink()
                    except Exception:
                        pass
                if not _oriented.exists():
                    _fixed = ImageOps.exif_transpose(_im)
                    if _fixed.mode in {"RGBA", "LA", "P"}:
                        _fixed = _fixed.convert("RGB")
                    _fixed.save(_oriented, format="JPEG", quality=95, optimize=True)
                return FileResponse(_oriented, media_type="image/jpeg", headers=_media_extra_headers)
        except Exception as _exc:
            print(f"⚠️ orient-serve fallback for object {object_id}: {_exc}")
            return FileResponse(_src, media_type=media_type_current, headers=_media_extra_headers)

    apply_trim = False
    if stored_trim and stored_trim.get("applied"):
        if trim_param_supplied:
            apply_trim = bool(trim)
        else:
            apply_trim = default_trim_enabled

    # Default: if no hints provided, return original (full) — orientation-normalised
    if not apply_trim and variant is None and display_for is None and not width and not height and not format:
        return _serve_oriented_original(src_path)

    # Derive a deterministic webview name for medium/custom
    if obj.object_key:
        ext = Path(obj.object_key).suffix.lower() or ".jpg"
        base_name = Path(obj.object_key).stem
    else:
        # For external URIs without object_key, use object_id
        ext = ".jpg"
        base_name = f"ext_{object_id}"

    if refresh:
        derivative_prefix = f"web_{base_name}"
        derivative_dirs = {generic_storage.webview_dir}
        if obj.tenant_id:
            derivative_dirs.add(generic_storage.webview_dir / obj.tenant_id)
        for derivative_dir in derivative_dirs:
            if not derivative_dir.exists():
                continue
            for cached_variant in derivative_dir.glob(f"{derivative_prefix}*"):
                try:
                    cached_variant.unlink()
                except Exception:
                    pass

    # Heuristics for target size/format
    target_format = (format or ("webp" if mime != "image/png" else "png")).lower()
    if target_format not in {"jpg", "jpeg", "png", "webp"}:
        target_format = "webp"
    q = quality or (70 if (display_for == "figma-feed" or variant == "medium") else 90)
    max_edge = None
    if variant == "thumbnail":
        # ALWAYS generate thumbnails on-the-fly (no longer using pre-generated files)
        # Pre-generated thumbnails are deprecated - all thumbnails are now dynamic
        max_edge = 320  # Default thumbnail width (increased from 300 to match video frame extraction)
    elif variant == "full":
        # margin/bg_color need the derivative pipeline too — full + margin
        # means "original size, canvas grown by margin" (no resize below
        # because max_edge stays None).
        if not apply_trim and not margin_spec_value:
            return _serve_oriented_original(src_path)
        max_edge = None
    else:
        # medium or custom
        max_edge = 1920 if variant == "medium" or variant is None else 1920
        if display_for == "figma-feed":
            max_edge = 1024
        if width or height:
            max_edge = max(width or 0, height or 0) or max_edge

    if apply_trim and variant is None and display_for is None and not width and not height:
        max_edge = None

    # If only format is specified (no sizing hints), don't resize - only convert format
    if variant is None and display_for is None and not width and not height and format:
        max_edge = None

    # Prepare destination path for derivative (in tenant subdirectory)
    suffix = "jpg" if target_format in {"jpg", "jpeg"} else target_format
    aspect_ratio_token = (
        f"_ar{int(round(target_aspect_ratio_value * 1000))}" if target_aspect_ratio_value else ""
    )
    trim_token = "_trim" if apply_trim else ""
    margin_token = ""
    if margin_spec_value:
        _mk, _mv = margin_spec_value
        margin_token = f"_m{'p' if _mk == 'pct' else ''}{int(_mv)}"
    if bg_rgba_value:
        margin_token += f"_bg{''.join(f'{c:02x}' for c in bg_rgba_value)}"
    dest_name = f"web_{base_name}_{max_edge}e{aspect_ratio_token}{trim_token}{margin_token}_q{q}.{suffix}"
    # Webview derivatives are now stored in tenant subdirectories
    dest_path = generic_storage.webview_dir / obj.tenant_id / dest_name

    if refresh and dest_path.exists():
        dest_path.unlink(missing_ok=True)

    if apply_trim:
        return serve_trimmed_image(
            src_path,
            target_format,
            q,
            max_edge,
            width,
            height,
            media_type_current,
            target_aspect_ratio_value,
            cache_path=dest_path,
        )

    # If derivative exists, serve it (#5290: only a finished, non-empty file)
    if _cache.ready(dest_path):
        media_type = {
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "png": "image/png",
            "webp": "image/webp",
        }.get(suffix, "image/jpeg")
        return FileResponse(dest_path, media_type=media_type, headers=_media_extra_headers)

    # Generate derivative and persist
    try:
        is_svg_asset = mime in {"image/svg", "image/svg+xml"} or src_path.suffix.lower() == ".svg"
        if is_svg_asset:
            if not CAIROSVG_AVAILABLE:
                raise RuntimeError("CairoSVG not installed for SVG conversion")
            with open(src_path, "rb") as svg_file:
                svg_bytes = svg_file.read()
            raster_bytes = svg2png(bytestring=svg_bytes)  # type: ignore[arg-type]
            base_image = Image.open(BytesIO(raster_bytes))
        else:
            base_image = Image.open(src_path)

        # Honour EXIF orientation so derivatives of rotated photos (iPhone
        # Orientation=6/8) aren't served sideways — resizing otherwise bakes the
        # raw pixels AND drops the tag, leaving the browser no way to correct.
        base_image = ImageOps.exif_transpose(base_image)

        with base_image as img:
            w, h = img.size
            if width and height:
                if target_aspect_ratio_value:
                    source_ratio = (w / float(h)) if h else 1.0
                    bounding_ratio = width / float(height)
                    if source_ratio >= bounding_ratio:
                        target_w = width
                        target_h = max(int(round(width / max(source_ratio, 1e-9))), 1)
                    else:
                        target_h = height
                        target_w = max(int(round(height * source_ratio)), 1)
                else:
                    target_w, target_h = width, height
            elif max_edge:
                # #5429: a size limit only shrinks, never enlarges (as the trim path does).
                edge = min(max_edge, max(w, h))
                if w >= h:
                    target_w = edge
                    target_h = max(int(h * (edge / max(w, 1))), 1)
                else:
                    target_h = edge
                    target_w = max(int(w * (edge / max(h, 1))), 1)
            else:
                target_w, target_h = w, h

            out = img.convert("RGB") if img.mode in ("RGBA", "LA", "P") and target_format in {"jpg", "jpeg"} else img.copy()
            out = out.resize((target_w, target_h), Image.Resampling.LANCZOS)
            out = _apply_margin(out, margin_spec_value, target_format, bg_rgba_value)
            out = _apply_letterbox_aspect_ratio(out, target_aspect_ratio_value, target_format, bg_rgba_value)
            save_kwargs = {}
            if target_format in {"jpg", "jpeg"}:
                save_kwargs = {"quality": q, "optimize": True}
            elif target_format == "webp":
                save_kwargs = {"quality": q, "method": 6}
            with _cache.atomic_target(dest_path) as tmp:
                out.save(tmp, format=("JPEG" if target_format in {"jpg", "jpeg"} else target_format.upper()), **save_kwargs)
    except HTTPException:
        raise
    except UnidentifiedImageError:
        # #3285: image/* by MIME type, but no decoder (AutoCAD .dwg as
        # image/vnd.dwg, ...). The portal grid asked for webp previews and got
        # 500 every time; the original stays available without parameters.
        raise HTTPException(status_code=415, detail={
            "error": "no image variants for this file type; fetch the original without parameters",
            "code": "variant_unsupported", "mime_type": mime})
    except Exception as e:
        # No server path in the answer (#3285: it used to echo the full file path).
        print(f"⚠️ derivative generation failed object={object_id}: {type(e).__name__}: {e}", flush=True)
        raise HTTPException(status_code=500, detail={"error": "derivative generation failed", "code": "derivative_failed"})

    media_type = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
    }.get(suffix, "image/jpeg")
    return FileResponse(dest_path, media_type=media_type, headers=_media_extra_headers)


@router.get("/media/{object_id}/trim-bounds")
def get_media_trim_bounds(
    object_id: int,
    generate: bool = Query(True, description="Auto-generate trim bounds if missing"),
    return_type: str = Query("rect", description="rect | polygon - Return bounding rect or contour polygon"),
    simplify: float = Query(0.002, description="Polygon simplification factor (0.001-0.05, lower = more detail)"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
) -> Dict[str, Any]:
    """
    Get trim bounds for an image as JSON.

    Returns the trim bounding box coordinates or contour polygon.

    Response format (rect):
    {
        "type": "rect",
        "width": 1920,          // Original image width
        "height": 1080,         // Original image height
        "trim_width": 1800,     // Trimmed width
        "trim_height": 1000,    // Trimmed height
        "x1": 60,              // Left edge (pixels)
        "y1": 40,              // Top edge (pixels)
        "x2": 1860,            // Right edge (pixels)
        "y2": 1040,            // Bottom edge (pixels)
        "normalized": [0.03125, 0.037, 0.96875, 0.963],  // [x1, y1, x2, y2] normalized to 0-1
        "applied": true        // Whether trim was actually needed
    }

    Response format (polygon):
    {
        "type": "polygon",
        "width": 1920,
        "height": 1080,
        "points": [[x1, y1], [x2, y2], ...],  // Pixel coordinates
        "normalized_points": [[0.05, 0.1], [0.95, 0.1], ...],  // Normalized 0-1
        "point_count": 24
    }
    """
    # Get storage object from database
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    _anonym_verbergen(obj, current_user)  # #5748

    if not obj:
        raise HTTPException(status_code=404, detail="Storage object not found")
    _check_media_access(obj, current_user, db)  # #2914

    # Check permissions
    # Tenant ownership is resolved from the API key by the dedicated tenancy
    # dependency above. The legacy User model has no tenant_id attribute;
    # reading it here made every authenticated trim-bounds request crash.
    # #3597: a public object is public for everyone, as on /media and /objects;
    # the tenant check only guards non-public objects.
    resolved_tenant_id = tenant_id or "public"
    if obj.tenant_id != "public" and not obj.is_public:
        if resolved_tenant_id != obj.tenant_id:
            raise HTTPException(status_code=403, detail="Access denied")

    # Check if it's an image
    mime = obj.mime_type or ""
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="Object is not an image")

    # Get existing trim bounds from metadata
    context_meta = obj.ai_context_metadata or {}
    if not isinstance(context_meta, dict):
        context_meta = {}

    stored_trim = context_meta.get("trim_bounds")

    # Auto-generate if missing and requested
    if generate and (not stored_trim or not stored_trim.get("normalized")):
        try:
            # Resolve file path (handles both local and external URIs)
            src_path = _resolve_storage_object_path(obj)

            # Generate trim metadata
            generated_meta = _generate_trim_metadata_from_image(src_path)

            if generated_meta:
                # Save to database
                context_meta["trim_bounds"] = generated_meta
                db.query(StorageObject).filter(StorageObject.id == object_id).update(
                    {"ai_context_metadata": context_meta},
                    synchronize_session=False
                )
                db.commit()
                stored_trim = generated_meta
                print(f"✅ Generated trim bounds for object {object_id}")
        except Exception as exc:
            db.rollback()
            print(f"⚠️ Failed to generate trim bounds for object {object_id}: {exc}")
            raise HTTPException(status_code=500, detail=f"Failed to compute trim bounds: {exc}")

    # Handle polygon request
    if return_type == "polygon":
        if not OPENCV_AVAILABLE:
            raise HTTPException(status_code=501, detail="OpenCV not available - polygon extraction not supported")

        try:
            # Resolve file path (handles both local and external URIs)
            src_path = _resolve_storage_object_path(obj)

            # Generate polygon contour
            polygon_data = _generate_contour_polygon_from_image(src_path, simplify)
            return polygon_data

        except ImportError as exc:
            raise HTTPException(status_code=501, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to compute polygon: {exc}")

    # Default: return rect bounds
    if not stored_trim:
        raise HTTPException(status_code=404, detail="Trim bounds not available")

    # Add type field and scale factor for consistency
    result = dict(stored_trim)
    result["type"] = "rect"
    # Scale factor: how much of the original the content fills (0-1)
    # Used by renderers to normalize visual size after trim
    w = result.get("width", 1)
    h = result.get("height", 1)
    tw = result.get("trim_width", w)
    th = result.get("trim_height", h)
    result["scale_x"] = round(tw / w, 4) if w else 1.0
    result["scale_y"] = round(th / h, 4) if h else 1.0
    result["scale"] = round(max(tw / w, th / h), 4) if w and h else 1.0
    return result


# ---------------------------------------------------------------------------
# Face-detection focal point (AI-cost-free, opt-in) — Content-Post #4225.
#
# Computes the center of the primary face in an image so downstream consumers
# (e.g. WebConverter) can set object-position for portrait crops instead of
# blindly cropping to the middle/top. Runs entirely locally via OpenCV-YuNet
# (see storage/face_focal.py) — no external AI, no network. Default-off: the
# focal point is only computed when a caller explicitly asks (lazy GET below,
# force POST, or the X-Compute-Focal upload header). Once computed it is cached
# in ai_context_metadata["focal_point"], so site-rebuilds pay zero CPU.
# ---------------------------------------------------------------------------

def _compute_and_store_focal(obj: Any, db: Session, object_id: int) -> Dict[str, Any]:
    """Detect faces on the object's image, persist + return the focal result.

    Raises HTTPException with an honest status on decode/model failure.
    """
    from storage.face_focal import compute_focal_point, FaceDetectionUnavailable

    src_path = _resolve_storage_object_path(obj)
    try:
        result = compute_focal_point(src_path)
    except FaceDetectionUnavailable as exc:
        raise HTTPException(status_code=501, detail=f"Face detection unavailable: {exc}")
    except ValueError as exc:
        # Empty/corrupt/undecodable file — honest 422 instead of a 500.
        raise HTTPException(status_code=422, detail=f"Cannot compute focal point: {exc}")

    context_meta = obj.ai_context_metadata or {}
    if not isinstance(context_meta, dict):
        context_meta = {}
    context_meta["focal_point"] = result
    try:
        db.query(StorageObject).filter(StorageObject.id == object_id).update(
            {"ai_context_metadata": context_meta},
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to persist focal point: {exc}")
    print(f"✅ Computed focal point for object {object_id}: {result.get('focal_point')}")
    return result


def _focal_access_check(object_id: int, db: Session, current_user: Optional[User]) -> Any:
    """Load an image object for focal ops (public-by-ID like the media endpoint)."""
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    _anonym_verbergen(obj, current_user)  # #5748
    if not obj:
        raise HTTPException(status_code=404, detail="Storage object not found")
    # Same gates as the media endpoint: who may see it (#2914), then the
    # safety verdict (451 if quarantined, owner/admin bypass).
    _check_media_access(obj, current_user, db)
    _check_quarantine(obj, current_user, db)
    mime = (obj.mime_type or "").lower()
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="Focal point is only available for images")
    return obj


# Manual focal point (OnealServ, Alex 2026-10-20): YuNet only finds faces, so a
# rider in a helmet or a banner of goggles has no automatic point. The owner can
# set one by hand. It lives next to the face result in
# ai_context_metadata["focal_point_manual"], wins over it on every read, and a
# face recompute (POST) leaves it alone.
class ManualFocalRequest(BaseModel):
    x_pct: float = Field(..., ge=0, le=100, description="0-100, from the left edge of the image")
    y_pct: float = Field(..., ge=0, le=100, description="0-100, from the top edge of the image")
    note: Optional[str] = Field(None, max_length=200, description="What the point marks, e.g. 'Brille'")


def _with_manual_focal(context_meta: Dict[str, Any], face: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The focal answer callers see: the manual point if set, else the face result.

    Face fields (faces, model, computed_at …) are kept when they were computed,
    so a consumer still sees what YuNet found under a manual point.
    """
    manual = context_meta.get("focal_point_manual")
    if isinstance(manual, dict) and "x_pct" in manual and "y_pct" in manual:
        out = dict(face or {})
        out["focal_point"] = {"x_pct": manual["x_pct"], "y_pct": manual["y_pct"], "source": "manual"}
        out["source"] = "manual"
        out["note"] = manual.get("note")
        out["set_at"] = manual.get("set_at")
        return out
    if face is None:
        return None
    out = dict(face)
    if isinstance(out.get("focal_point"), dict):
        out["focal_point"] = {**out["focal_point"], "source": "face"}
        out["source"] = "face"
    else:
        out["source"] = None
    return out


def _focal_owner_check(object_id: int, db: Session, current_user: User, tenant_id: str) -> Any:
    """Load an image object for a focal WRITE: own tenant, owner or real admin (as PATCH)."""
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id,
    ).first()
    if not obj or (obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db)):
        raise HTTPException(status_code=404, detail="Not found or forbidden")
    if not (obj.mime_type or "").lower().startswith("image/"):
        raise HTTPException(status_code=400, detail="Focal point is only available for images")
    return obj


def _store_context_meta(db: Session, object_id: int, context_meta: Dict[str, Any]) -> None:
    try:
        db.query(StorageObject).filter(StorageObject.id == object_id).update(
            {"ai_context_metadata": context_meta},
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to persist focal point: {exc}")


@router.get("/media/{object_id}/focal")
def get_media_focal_point(
    object_id: int,
    generate: bool = Query(True, description="Auto-compute focal point if missing (cached after)"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
) -> Dict[str, Any]:
    """Get the face-detection focal point for an image.

    Response::

        {
          "focal_point": {"x_pct": 50.2, "y_pct": 24.7} | null,
          "faces_detected": 1,
          "faces": [{"x_pct", "y_pct", "w_pct", "h_pct", "confidence", "is_primary"}],
          "image_width", "image_height", "model", "computed_at"
        }

    ``focal_point`` is the center of the primary (largest, center-tiebreak) face,
    ``x_pct``/``y_pct`` in 0-100. ``null`` when no face is found — consumers then
    fall back to ``object-position: top``. Computed lazily on first call (unless
    ``generate=false``) and cached; use POST to force a recompute.

    A point set by hand (PUT) wins: ``focal_point.source`` and ``source`` say
    ``"manual"`` or ``"face"``; with a manual point no face detection runs.
    """
    obj = _focal_access_check(object_id, db, current_user)

    context_meta = obj.ai_context_metadata or {}
    if not isinstance(context_meta, dict):
        context_meta = {}
    cached = context_meta.get("focal_point")
    if not (isinstance(cached, dict) and cached.get("computed_at")):
        cached = None
    if cached is not None or isinstance(context_meta.get("focal_point_manual"), dict):
        return _with_manual_focal(context_meta, cached)

    if not generate:
        raise HTTPException(status_code=404, detail="Focal point not computed yet")

    return _with_manual_focal(context_meta, _compute_and_store_focal(obj, db, object_id))


@router.post("/media/{object_id}/focal")
def recompute_media_focal_point(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
) -> Dict[str, Any]:
    """Force-recompute the face focal point and return the result.

    A point set by hand stays and still wins; only the face part is redone.
    """
    obj = _focal_access_check(object_id, db, current_user)
    context_meta = obj.ai_context_metadata if isinstance(obj.ai_context_metadata, dict) else {}
    return _with_manual_focal(context_meta, _compute_and_store_focal(obj, db, object_id))


@router.put("/media/{object_id}/focal")
def set_manual_focal_point(
    object_id: int,
    payload: ManualFocalRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    """Set the focal point by hand (owner or admin). No face is needed."""
    obj = _focal_owner_check(object_id, db, current_user, tenant_id)
    context_meta = dict(obj.ai_context_metadata) if isinstance(obj.ai_context_metadata, dict) else {}
    context_meta["focal_point_manual"] = {
        "x_pct": round(float(payload.x_pct), 2),
        "y_pct": round(float(payload.y_pct), 2),
        "note": (payload.note or "").strip() or None,
        "set_at": datetime.utcnow().isoformat() + "Z",
    }
    _store_context_meta(db, object_id, context_meta)
    face = context_meta.get("focal_point")
    return _with_manual_focal(context_meta, face if isinstance(face, dict) and face.get("computed_at") else None)


@router.delete("/media/{object_id}/focal/manual")
def delete_manual_focal_point(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    """Drop the hand-set point; reads fall back to face detection."""
    obj = _focal_owner_check(object_id, db, current_user, tenant_id)
    context_meta = dict(obj.ai_context_metadata) if isinstance(obj.ai_context_metadata, dict) else {}
    removed = context_meta.pop("focal_point_manual", None) is not None
    if removed:
        _store_context_meta(db, object_id, context_meta)
    face = context_meta.get("focal_point")
    return {
        "manual_removed": removed,
        "focal": _with_manual_focal(context_meta, face if isinstance(face, dict) and face.get("computed_at") else None),
    }


@router.get("/batch/focal")
def get_batch_focal_points(
    object_ids: List[int] = Query(..., alias="id", description="List of storage object IDs"),
    generate: bool = Query(False, description="Auto-compute focal point for objects that lack it"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
) -> Dict[str, Any]:
    """Batch focal points: map of object_id -> focal result.

    Efficient path for site-builds that iterate over many portraits. With
    ``generate=false`` (default) only already-cached focal points are returned;
    missing ones are omitted. With ``generate=true`` missing focal points are
    computed + cached on the fly. Per-object failures are reported under
    ``errors`` instead of failing the whole batch.

    Points set by hand (PUT) are returned in both modes and win over faces.

    Example: ``/storage/batch/focal?id=1763&id=3571&generate=true``
    """
    result: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for oid in object_ids:
        try:
            obj = _focal_access_check(oid, db, current_user)
        except HTTPException as exc:
            errors[str(oid)] = str(exc.detail)
            continue
        context_meta = obj.ai_context_metadata or {}
        if not isinstance(context_meta, dict):
            context_meta = {}
        cached = context_meta.get("focal_point")
        if not (isinstance(cached, dict) and cached.get("computed_at")):
            cached = None
        if cached is not None or isinstance(context_meta.get("focal_point_manual"), dict):
            result[str(oid)] = _with_manual_focal(context_meta, cached)
            continue
        if not generate:
            continue
        try:
            result[str(oid)] = _with_manual_focal(context_meta, _compute_and_store_focal(obj, db, oid))
        except HTTPException as exc:
            errors[str(oid)] = str(exc.detail)
    payload: Dict[str, Any] = {"focal_points": result}
    if errors:
        payload["errors"] = errors
    return payload


@router.get("/batch/trim-bounds")
def get_batch_trim_bounds(
    object_ids: List[int] = Query(..., alias="id", description="List of storage object IDs"),
    generate: bool = Query(False, description="Auto-generate trim bounds if missing"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
) -> Dict[str, Any]:
    """
    Batch get trim bounds for multiple storage objects.

    Returns a map of object_id → trim_bounds.
    Objects without trim bounds are omitted from the result.

    Example: /storage/media/batch/trim-bounds?id=1763&id=3571&id=4200
    """
    # #2914: the old first line read current_user.tenant_id (no such column)
    # and 500ed for every authenticated caller.
    objects = db.query(StorageObject).filter(
        StorageObject.id.in_(object_ids)
    ).all()

    results: Dict[str, Any] = {}

    for obj in objects:
        try:
            _check_media_access(obj, current_user, db)  # #2914
        except HTTPException:
            continue
        # Skip non-images
        if not (obj.mime_type or "").startswith("image/"):
            continue

        context_meta = obj.ai_context_metadata or {}
        if not isinstance(context_meta, dict):
            context_meta = {}

        stored_trim = context_meta.get("trim_bounds")

        # Auto-generate if requested and missing
        if generate and (not stored_trim or not stored_trim.get("applied")):
            try:
                src_path = _resolve_storage_object_path(obj)
                generated_meta = _generate_trim_metadata_from_image(src_path)
                if generated_meta and generated_meta.get("applied"):
                    context_meta["trim_bounds"] = generated_meta
                    db.query(StorageObject).filter(StorageObject.id == obj.id).update(
                        {"ai_context_metadata": context_meta}, synchronize_session=False
                    )
                    stored_trim = generated_meta
            except Exception:
                pass

        if stored_trim and stored_trim.get("applied"):
            w = stored_trim.get("width", 1)
            h = stored_trim.get("height", 1)
            tw = stored_trim.get("trim_width", w)
            th = stored_trim.get("trim_height", h)
            results[str(obj.id)] = {
                "normalized": stored_trim.get("normalized"),
                "scale_x": round(tw / w, 4) if w else 1.0,
                "scale_y": round(th / h, 4) if h else 1.0,
                "scale": round(max(tw / w, th / h), 4) if w and h else 1.0,
                "trim_width": tw,
                "trim_height": th,
                "width": w,
                "height": h,
            }

    if generate:
        try:
            db.commit()
        except Exception:
            db.rollback()

    return {
        "count": len(results),
        "total_requested": len(object_ids),
        "bounds": results,
    }


_PROXY_SAFE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
}


@router.get("/proxy")
async def proxy_external_image(
    url: str = Query(..., description="External image URL to proxy"),
    current_user: User = Depends(get_current_user),
    width: Optional[int] = Query(None, ge=1, description="Target width in pixels"),
    height: Optional[int] = Query(None, ge=1, description="Target height in pixels"),
    format: Optional[str] = Query(None, description="Output format: jpg | png | webp"),
    quality: Optional[int] = Query(None, ge=1, le=100, description="JPEG/WebP quality (1-100)"),
):
    """
    Proxy and transform external images with caching.
    
    This endpoint:
    1. Fetches the external image (with 24h cache)
    2. Applies transformations (resize, format conversion, quality)
    3. Caches the transformed result
    4. Returns the optimized image
    
    Example:
        /storage/proxy?url=https://example.com/image.png&width=400&format=webp&quality=80
    """
    try:
        # Fetch external file (uses cache automatically)
        data, metadata = await fetch_external_file(url, use_cache=True)
        
        # Determine source format from content-type
        content_type = metadata.get('content-type', 'image/jpeg')
        
        # #2912: never pass the remote body through. It is always decoded as a
        # raster image and re-encoded, so no HTML/SVG/JS can be served from
        # this origin, whatever Content-Type the remote claims.
        from PIL import Image, UnidentifiedImageError
        from io import BytesIO

        try:
            img = Image.open(BytesIO(data))
            img.load()
        except (UnidentifiedImageError, OSError, ValueError):
            raise HTTPException(status_code=415, detail={"error": "not a raster image", "code": "proxy_not_image"})
        if not format:
            src = (img.format or "").upper()
            format = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}.get(src, "webp")
        
        # Resize if requested
        if width or height:
            w, h = img.size
            if width and height:
                target_w, target_h = width, height
            elif width:
                target_w = width
                target_h = int(h * (width / max(w, 1)))
            else:  # height only
                target_h = height
                target_w = int(w * (height / max(h, 1)))
            
            if img.mode in ('P', 'PA'):
                img = img.convert('RGBA')
            img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

        # Convert format if requested
        target_format = (format or "webp").lower()
        if target_format not in {"jpg", "jpeg", "png", "webp"}:
            target_format = "webp"
        
        # Convert to RGB if saving as JPEG
        if target_format in {"jpg", "jpeg"} and img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGB")
        
        # Save to bytes
        output = BytesIO()
        save_kwargs = {}
        if target_format in {"jpg", "jpeg"}:
            save_kwargs = {"quality": quality or 85, "optimize": True}
            pil_format = "JPEG"
            media_type = "image/jpeg"
        elif target_format == "webp":
            save_kwargs = {"quality": quality or 85, "method": 6}
            pil_format = "WEBP"
            media_type = "image/webp"
        else:  # png
            save_kwargs = {"optimize": True}
            pil_format = "PNG"
            media_type = "image/png"
        
        img.save(output, format=pil_format, **save_kwargs)
        output.seek(0)
        
        return Response(content=output.read(), media_type=media_type, headers=_PROXY_SAFE_HEADERS)

    except HTTPException:
        raise
    except httpx.HTTPError as e:
        from storage.safe_fetch import OutboundBlocked
        if isinstance(e, OutboundBlocked):
            raise HTTPException(status_code=400, detail={"error": "url not allowed", "code": "outbound_blocked"})
        raise HTTPException(status_code=502, detail="Failed to fetch external URL")
    except Exception:
        raise HTTPException(status_code=500, detail="Image processing failed")


def _anon_hidden_collections() -> List[str]:
    """Collections never shown in the keyless listing (Issue #2418).

    Public-by-id is not the same as discoverable: files people hand to an
    agent in the portal are stored public so the chat can show them, but
    nobody expects them in a list anyone on the internet can page through.
    """
    raw = os.getenv("STORAGE_ANON_HIDDEN_COLLECTIONS", "cloud-uploads")
    return [c.strip() for c in raw.split(",") if c.strip()]


def _strip_owner_for_anonymous(response_obj):
    """Who owns a public file is not public (Issue #2418), nor whose tenant it came from (#4007)."""
    response_obj.owner_email = None
    response_obj.owner_user_id = None
    response_obj.origin_tenant = None
    return _strip_location_for_strangers(response_obj)


# Where a file lies on this host or in its owner's Drive.
_INTERNAL_CONTEXT_KEYS = ("file_path", "binding", "upstream")


def _strip_location_for_strangers(response_obj):
    """A public file is public, the folder it comes from is not (#6488): an
    absolute path names accounts, customers and their folders. A relative
    reference_path is only a label its uploader chose (#3043) and stays."""
    if (response_obj.reference_path or "").startswith("/"):
        response_obj.reference_path = None
    response_obj.upstream_name = None
    if _webseiten.ist_webseite(response_obj):
        response_obj.latitude = response_obj.longitude = None  # #6443: like the file itself
    ctx = response_obj.ai_context_metadata
    if isinstance(ctx, dict):
        response_obj.ai_context_metadata = {k: v for k, v in ctx.items() if k not in _INTERNAL_CONTEXT_KEYS}
    return response_obj


@router.get("/objects/{object_id}", response_model=StorageObjectResponse)
def get_object_metadata(
    object_id: int,
    request: Request,
    db: Session = Depends(get_db),
    # Optional auth: the handler below already gates non-public objects itself
    # ("if not obj.is_public: 401/403"). The mandatory dependency rejected the
    # request before that logic ran, so metadata for a PUBLIC object needed a
    # key even though its bytes were freely fetchable via /storage/media/{id}.
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
):
    # Try tenant-specific first, then public
    obj = None
    if tenant_id:
        obj = db.query(StorageObject).filter(
            StorageObject.id == object_id,
            StorageObject.tenant_id == tenant_id
        ).first()

    # If not found and no tenant_id, try public objects
    if not obj:
        obj = db.query(StorageObject).filter(
            StorageObject.id == object_id,
            StorageObject.is_public == True
        ).first()

    # Still nothing, but the caller is a real admin: look it up across tenants.
    # Without this the metadata view contradicted the media view — /storage/
    # media/101999 served a 3.5 MB PNG while this endpoint answered 404 for the
    # same id, because the object lives in tenant "arkturian" while a caller
    # without a tenant key resolves to the default tenant (3dApi report
    # 2026-08-05). Callers that decide on the metadata whether an object is
    # usable were being told "does not exist" about a perfectly good file.
    if not obj and _is_privileged_admin(current_user, db):
        obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()

    # #3329: an intern object of another tenant, read by a narrowed agent
    # whose verified tenants the gateway names (X-Grant-Scope-Tenants).
    if not obj and _grant_restrict.trusted_tenants(db):
        cand = db.query(StorageObject).filter(StorageObject.id == object_id).first()
        if _grant_restrict.level_readable(cand, db):
            obj = cand

    if current_user is None:
        # #5748: anonymous lookups of a non-public number used to answer 401
        # (found in the default tenant) or 404 (missing) — countable.
        _anonym_verbergen(obj, current_user)
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")

    # Check permissions
    granted = _gateway_reads_granted(obj, current_user, db)
    if not obj.is_public:
        if not current_user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if (obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db)
                and not _grant_restrict.level_readable(obj, db)  # #3329: personal/intern via the gateway
                and not granted):
            raise HTTPException(status_code=403, detail="Forbidden")
    # Confidential, tombstoned or expired objects: same answer as on the byte
    # routes. Until #3029 only anonymous callers were held back from
    # private_media, so any tenant key read OCR, transcripts and hls_url of
    # objects that were is_public=1 and private_media=true.
    # A grant for the narrowed agent stands in for the owner here, as a signed
    # link does on the byte routes; the safety verdict still applies.
    _check_presence_and_privacy(obj, current_user, db, signed=granted, metadata=True)

    response_obj = StorageObjectResponse.from_orm(obj)

    # Build URLs dynamically based on object ID and current request
    base_url = get_base_url_from_request(request)
    urls = build_storage_urls(
        object_id=obj.id,
        tenant_id=obj.tenant_id,
        checksum=obj.checksum,
        metadata_json=obj.metadata_json,
        base_url=base_url,
        storage_mode=obj.storage_mode,
        stored_file_url=obj.file_url if obj.file_url else None,
        mime_type=obj.mime_type,
    )
    response_obj.file_url = urls["file_url"]
    response_obj.thumbnail_url = urls["thumbnail_url"]
    response_obj.webview_url = urls["webview_url"]
    response_obj.share_url = build_share_url(obj.id, obj.original_filename, bool(obj.is_public), obj.checksum)
    # #2568: the owner and real admins see the scopes the object is bound to.
    # Before, GET always said null, and agents read that as "not bound".
    if current_user is not None and (obj.owner_user_id == current_user.id or _is_privileged_admin(current_user, db)):
        from models import MediaGrant
        _scopes = [g.scope for g in db.query(MediaGrant).filter(MediaGrant.object_id == obj.id).order_by(MediaGrant.id)]
        response_obj.grant_scope = ",".join(_scopes) or None

    # Check for HLS files if this is a video or pre-transcoded zip
    if (obj.mime_type and obj.mime_type.startswith("video/")) or \
       (obj.mime_type and obj.mime_type in ["application/zip", "application/x-zip-compressed"] and
        obj.original_filename and obj.original_filename.lower().endswith('.zip')):
        try:
            path = generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id)
            basename = Path(obj.object_key).stem
            hls_dir_path = path.parent / basename

            master = hls_dir_path / "master.m3u8"
            if master.exists():
                response_obj.hls_url = build_hls_url(obj.tenant_id or tenant_id, basename)
                response_obj.transcoding_status = "completed"  # Set status to completed when HLS exists
                size_file = hls_dir_path / "hls_size.txt"
                if size_file.exists():
                    try:
                        with open(size_file, "r") as f:
                            response_obj.transcoded_file_size_bytes = int(f.read())
                    except Exception:
                        pass
            elif (hls_dir_path / "error.log").exists():
                response_obj.transcoding_status = "failed"
                try:
                    with open(hls_dir_path / "error.log", "r") as f:
                        response_obj.transcoding_error = f.read()
                except Exception:
                    pass
        except Exception:
            pass

    # #6125: private objects get the signed HLS path.
    response_obj.hls_url = _hls_zugang.url_fuer(obj, response_obj.hls_url)

    if getattr(obj, "encrypted", False):
        response_obj.thumbnail_url = None
        response_obj.webview_url = None
        response_obj.share_url = None
        response_obj.hls_url = None
        # The real name only for the owner itself — never for the public
        # default master (the MCP gateway's identity) and never for operators.
        if current_user is not None and obj.owner_user_id == current_user.id \
                and not _is_public_default_master(current_user) \
                and _shared_owner_direct_ok(obj, current_user, db):
            from storage import encrypted_io as _eio
            from storage.encryption import EncryptionError, unwrap_dek
            try:
                _dek, _ = unwrap_dek(obj)
                response_obj.original_filename = _eio.real_filename(obj, _dek) or response_obj.original_filename
            except EncryptionError:
                pass  # metadata stays readable while the KMS is down; the name waits

    if current_user is None:
        _strip_owner_for_anonymous(response_obj)
    elif _tenant_wall.foreign(obj, db) or (
            obj.owner_user_id != current_user.id and obj.tenant_id != tenant_id
            and not granted and not _is_privileged_admin(current_user, db)):
        _strip_location_for_strangers(response_obj)  # tenant keys ship in browser bundles (#2998)
    return response_obj


@router.get("/list", response_model=StorageListResponse)
def list_objects(
    request: Request,
    mine: bool = True,
    context: Optional[str] = None,
    collection_id: Optional[str] = None,
    collection_like: Optional[str] = Query(None, description="Case-insensitive contains filter for collection_id (use %25 for % wildcards)"),
    link_id: Optional[str] = None,
    ext: Optional[str] = Query(None, description="Filter by original_filename extension, e.g. 'png'"),
    name: Optional[str] = Query(None, description="Filter by filename (contains, case-insensitive)"),
    search: Optional[str] = Query(None, description="Full-text search across filename, title, description, ai_title, ai_tags (case-insensitive)"),
    mime_type: Optional[str] = Query(None, description="Filter by MIME type prefix, e.g. 'video' matches video/*, 'image/png' matches exactly"),
    has_hls: Optional[bool] = Query(None, description="Filter to only objects that have HLS transcoded streams (true) or lack them (false)"),
    min_id: Optional[int] = Query(None, description="Only return objects with id >= min_id"),
    max_id: Optional[int] = Query(None, description="Only return objects with id <= max_id"),
    id: Optional[int] = Query(None, description="Return only the object with this exact id (within the tenant) — exact-id lookup for admin deep-links"),
    sort: Optional[str] = Query(None, description="Sort field: 'created_at' (default), 'id', 'filename', 'file_size'. Prefix with '-' for asc, default desc."),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    limit: int = Query(100, ge=1, le=5000),
    tenant: Optional[str] = Query(None, description="Keyless calls only: restrict the public listing to one tenant (with a key the tenant comes from the key)"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_current_user_optional),
    tenant_id: Optional[str] = Depends(get_tenant_id_optional),
):
    # Keyless public listing: /storage/media/{id} has always been public-by-ID,
    # but listing required a key — so every browser gallery had to ship one,
    # which in practice meant the MASTER key sitting in a public JS bundle
    # (vod, 2026-08-02). Without a key we now serve a strictly narrowed view:
    # only is_public=true, never private_media, never tombstoned, and the
    # ownership filter is meaningless (there is no "mine"). Everything an
    # anonymous caller can see here, it could already fetch by ID.
    anonymous = current_user is None
    if anonymous:
        mine = False

    # Join with User table to get owner email
    q = db.query(StorageObject, User.email.label('owner_email')).outerjoin(User, StorageObject.owner_user_id == User.id)

    # Filter by tenant_id first for performance. Skipped for anonymous callers:
    # without a key the tenant dependency falls back to DEFAULT_TENANT_ID, which
    # would silently hide every public object stored under a different tenant
    # (arkturian's FloraFauna vs. arkserver's default → 0 results). Public is
    # public regardless of tenant; callers can still narrow with ?tenant=.
    if not anonymous:
        q = q.filter(StorageObject.tenant_id == tenant_id)
    elif tenant:
        q = q.filter(StorageObject.tenant_id == tenant)

    if anonymous:
        q = q.filter(StorageObject.is_public.is_(True))
        q = q.filter(StorageObject.tombstoned_at.is_(None))
        # private_media lives inside metadata_json. COALESCE is essential: for a
        # row that HAS metadata_json but no private_media key, json_extract
        # returns NULL, and `NOT (NULL = 1)` is NULL — i.e. not true — so a naive
        # filter silently dropped every object carrying any metadata at all
        # (12,657 public objects collapsed to the 321 with metadata_json IS NULL).
        q = q.filter(
            func.coalesce(func.json_extract(StorageObject.metadata_json, "$.private_media"), 0) != 1
        )
        _hidden = _anon_hidden_collections()
        if _hidden:
            q = q.filter(or_(StorageObject.collection_id.is_(None), ~StorageObject.collection_id.in_(_hidden)))

    # Exact-id lookup (admin deep-link / Search-ID): the most specific filter,
    # returns just that object regardless of pagination/other filters.
    if id is not None:
        q = q.filter(StorageObject.id == id)

    # Prioritize link_id to fetch all related items regardless of owner
    # Supports multiple link_ids separated by semicolon: "101554;101563"
    # Query for "101554" will match both "101554" and "101554;101563"
    if link_id:
        # Pattern: ';{search};' in ';{stored_value};' ensures exact key match
        # Use + operator which translates to || in SQLite
        from sqlalchemy import literal
        pattern = literal(';') + StorageObject.link_id + literal(';')
        q = q.filter(pattern.like(f'%;{link_id};%'))
    elif collection_id:
        q = q.filter(StorageObject.collection_id == collection_id)
    elif collection_like:
        like = f"%{collection_like}%"
        q = q.filter(StorageObject.collection_id.ilike(like))

    # Ownership scope. link_id / collection_id / collection_like used to switch
    # the owner filter off entirely, so any key of the tenant could list every
    # PRIVATE object of every other owner — ?collection_like=% returned all of
    # them with filenames, AI metadata, transcripts and the capability hls_url
    # (#2998, Befund 84). Grouping filters now only widen the view to objects a
    # stranger could already see: the caller's own rows plus foreign rows that
    # the anonymous listing above would show as well. Operators keep the full
    # view, and without a grouping filter mine=false stays operator-only.
    grouping = bool(link_id or collection_id or collection_like)
    operator_view = (not anonymous) and _is_privileged_admin(current_user, db)
    # #3958: a key with a route profile lists what its machine account stored,
    # never the foreign public rows a grouping filter would otherwise add.
    presented = None if anonymous else _presented_tenant_key(request, db)
    from storage import sammlungen as _sammlungen
    _themen = _sammlungen.liest(getattr(presented, "route_profile", None))
    if presented is not None and _themen is not None:
        # #5611: the theme reader and writer list their collection in their own
        # tenant, whoever stored the rows, and nothing else.
        if collection_id != _themen or link_id or collection_like or id is not None:
            raise HTTPException(status_code=403, detail={
                "error": f"this key lists only collection_id={_themen}", "code": "collection_required"})
        q = q.filter(StorageObject.tenant_id == presented.tenant_id,
                     StorageObject.collection_id == _themen,
                     StorageObject.tombstoned_at.is_(None))
    elif presented is not None and presented.route_profile is not None:
        q = q.filter(StorageObject.owner_user_id == current_user.id)
    elif anonymous:
        pass  # no ownership concept without a key — the public filter above rules
    elif operator_view and (grouping or not mine):
        pass
    elif grouping:
        foreign_visible = [
            StorageObject.is_public.is_(True),
            StorageObject.tombstoned_at.is_(None),
            func.coalesce(func.json_extract(StorageObject.metadata_json, "$.private_media"), 0) != 1,
        ]
        _hidden = _anon_hidden_collections()
        if _hidden:
            foreign_visible.append(or_(StorageObject.collection_id.is_(None), ~StorageObject.collection_id.in_(_hidden)))
        q = q.filter(or_(StorageObject.owner_user_id == current_user.id, and_(*foreign_visible)))
    else:
        q = q.filter(StorageObject.owner_user_id == current_user.id)

    _restrict = _grant_restrict.sql_filter(StorageObject, db)
    if _restrict is not None:
        q = q.filter(_restrict)
    _wall = _tenant_wall.sql_filter(StorageObject, db, mine=mine)  # #4007, #4087
    if _wall is not None:
        q = q.filter(_wall)
    if not operator_view:  # #3329 (c): a blocked object is listed to admins only
        q = q.filter(or_(StorageObject.abuse_status.is_(None), StorageObject.abuse_status != "hit"))

    if context:
        q = q.filter(StorageObject.context == context)
    
    if name:
        like = f"%{name}%"
        q = q.filter(StorageObject.original_filename.ilike(like))
    if ext:
        # Normalize and filter by file extension (case-insensitive)
        e = ext.lower().lstrip('.')
        like_ext = f"%.{e}"
        q = q.filter(StorageObject.original_filename.ilike(like_ext))

    # Full-text search across multiple fields
    if search:
        like_search = f"%{search}%"
        # NOTE: no local `from sqlalchemy import or_` here — that made `or_`
        # function-local and broke the anonymous-filter block above.
        q = q.filter(or_(
            StorageObject.original_filename.ilike(like_search),
            StorageObject.title.ilike(like_search),
            StorageObject.description.ilike(like_search),
            StorageObject.ai_title.ilike(like_search),
            StorageObject.ai_subtitle.ilike(like_search),
            StorageObject.ai_tags.ilike(like_search),
        ))

    # MIME type filter (prefix match: "video" matches "video/*", "image/png" matches exactly)
    if mime_type:
        if '/' in mime_type:
            q = q.filter(StorageObject.mime_type == mime_type)
        else:
            q = q.filter(StorageObject.mime_type.ilike(f"{mime_type}/%"))

    # ID range filters
    if min_id is not None:
        q = q.filter(StorageObject.id >= min_id)
    if max_id is not None:
        q = q.filter(StorageObject.id <= max_id)

    # Sorting
    order_col = StorageObject.created_at
    order_asc = False
    if sort:
        raw = sort.lstrip('-')
        if sort.startswith('-'):
            order_asc = True
        sort_map = {
            'created_at': StorageObject.created_at,
            'id': StorageObject.id,
            'filename': StorageObject.original_filename,
            'file_size': StorageObject.file_size_bytes,
        }
        order_col = sort_map.get(raw, StorageObject.created_at)

    # Total BEFORE pagination. Until 2026-09-10 this was len(page): every
    # caller saw total == limit and could not tell page 1 from the last page
    # (XCodeFieldshare, post 4961). Counted on the filtered query, so it
    # reflects exactly the caller's visibility; `has_hls` is a post-filter on
    # the filesystem and is deliberately NOT part of the count.
    total = q.order_by(None).count()

    q = q.order_by(order_col.asc() if order_asc else order_col.desc())

    # Pagination
    q = q.offset(offset)

    results = q.limit(limit).all()

    # Get base URL from request for dynamic URL building
    base_url = get_base_url_from_request(request)

    response_items: List[StorageObjectResponse] = []
    for storage_obj, owner_email in results:
        response_obj = StorageObjectResponse.from_orm(storage_obj)
        # DEBUG: Log transcoding status for ID 33648
        if storage_obj.id == 33648:
            print(f"DEBUG 33648: After from_orm, transcoding_status = {response_obj.transcoding_status}")
        # Add owner_email to the response
        response_obj.owner_email = owner_email
        # A foreign row reached through a grouping filter is shown as a stranger
        # sees it — tenant keys ship in browser bundles (#2998).
        if anonymous or (grouping and not operator_view and storage_obj.owner_user_id != current_user.id):
            _strip_owner_for_anonymous(response_obj)
        elif _tenant_wall.foreign(storage_obj, db):
            _strip_location_for_strangers(response_obj)  # #6488: another customer's agent behind the gateway

        # Build URLs dynamically based on object ID and current request
        urls = build_storage_urls(
            object_id=storage_obj.id,
            tenant_id=storage_obj.tenant_id,
            checksum=storage_obj.checksum,
            metadata_json=storage_obj.metadata_json,
            base_url=base_url,
            storage_mode=storage_obj.storage_mode,
            stored_file_url=storage_obj.file_url if storage_obj.file_url else None,
            mime_type=storage_obj.mime_type,
        )
        response_obj.file_url = urls["file_url"]
        response_obj.thumbnail_url = urls["thumbnail_url"]
        response_obj.webview_url = urls["webview_url"]
        response_obj.share_url = build_share_url(storage_obj.id, storage_obj.original_filename, bool(storage_obj.is_public), storage_obj.checksum)
        if getattr(storage_obj, "encrypted", False):
            # #3230: placeholder name in lists (no KMS call per row), no derivatives.
            response_obj.thumbnail_url = None
            response_obj.webview_url = None
            response_obj.share_url = None

        # Check for HLS files if this is a video or pre-transcoded zip
        if (storage_obj.mime_type and storage_obj.mime_type.startswith("video/")) or \
           (storage_obj.mime_type and storage_obj.mime_type in ["application/zip", "application/x-zip-compressed"] and
            storage_obj.original_filename and storage_obj.original_filename.lower().endswith('.zip')):
            try:
                path = generic_storage.absolute_path_for_key(storage_obj.object_key, storage_obj.tenant_id)
                basename = Path(storage_obj.object_key).stem
                hls_dir_path = path.parent / basename

                master = hls_dir_path / "master.m3u8"
                if master.exists():
                    response_obj.hls_url = build_hls_url(storage_obj.tenant_id or tenant_id, basename)
                    response_obj.transcoding_status = "completed"  # Set status to completed when HLS exists
                    size_file = hls_dir_path / "hls_size.txt"
                    if size_file.exists():
                        try:
                            with open(size_file, "r") as f:
                                response_obj.transcoded_file_size_bytes = int(f.read())
                        except Exception:
                            pass
                elif (hls_dir_path / "error.log").exists():
                    response_obj.transcoding_status = "failed"
                    try:
                        with open(hls_dir_path / "error.log", "r") as f:
                            error_content = f.read()
                        response_obj.transcoding_error = base64.b64encode(
                            error_content.encode("utf-8")
                        ).decode("ascii")
                    except Exception:
                        response_obj.transcoding_error = base64.b64encode(
                            "Could not read error log.".encode("utf-8")
                        ).decode("ascii")
                elif hls_dir_path.exists():
                    response_obj.transcoding_status = "processing"
                    try:
                        with open(hls_dir_path / "duration.txt", "r") as f:
                            duration = float(f.read())
                        with open(hls_dir_path / "pass.txt", "r") as f:
                            current_pass = int(f.read())

                        out_time_us = 0
                        progress_log = hls_dir_path / "progress.log"
                        if progress_log.exists():
                            with open(progress_log, "r") as f:
                                for line in f:
                                    if "out_time_us" in line:
                                        out_time_us = int(line.strip().split("=")[1])

                        current_time = out_time_us / 1_000_000
                        pass_progress = (current_time / duration) * 100 if duration > 0 else 0.0

                        total_progress = int(((current_pass - 1) * 25) + (pass_progress / 4))
                        response_obj.transcoding_progress = min(max(total_progress, 0), 99)
                    except Exception:
                        response_obj.transcoding_progress = 0
                else:
                    try:
                        with open("/var/log/transcode_queue.txt", "r") as f:
                            if storage_obj.object_key in f.read():
                                response_obj.transcoding_status = "queued"
                    except Exception:
                        pass
            except Exception:
                # Never let a single file's probing break the list
                pass

        # #6125: private objects get the signed HLS path.
        response_obj.hls_url = _hls_zugang.url_fuer(storage_obj, response_obj.hls_url)
        response_items.append(response_obj)

    # Post-query filter: has_hls (checked after URL building since HLS is filesystem-based)
    if has_hls is not None:
        response_items = [
            item for item in response_items
            if (bool(item.hls_url) == has_hls)
        ]
    
    return StorageListResponse(
        items=response_items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/files/{object_id}")
@_release_db_before_streaming
def download_file(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    # Try tenant-specific first, then public
    obj = None
    if tenant_id:
        obj = db.query(StorageObject).filter(
            StorageObject.id == object_id,
            StorageObject.tenant_id == tenant_id
        ).first()
    
    # If not found and no tenant_id, try public objects
    if not obj:
        obj = db.query(StorageObject).filter(
            StorageObject.id == object_id,
            StorageObject.is_public == True
        ).first()
    
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    if getattr(obj, "encrypted", False):
        # #3230: one read path for ciphertext (rights, decryption, decrypt log).
        raise HTTPException(status_code=409, detail={
            "error": f"encrypted object: read it via /storage/media/{object_id}", "code": "encrypted_use_media"})

    # Safety quarantine
    _check_quarantine(obj, current_user, db)

    # Check permissions
    if not obj.is_public:
        if not current_user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
            raise HTTPException(status_code=403, detail="Forbidden")
    path = generic_storage.absolute_path_for_key(obj.object_key, obj.tenant_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File missing")
    obj.download_count = (obj.download_count or 0) + 1
    db.commit()
    return FileResponse(path, media_type=obj.mime_type, headers={"Content-Disposition": "inline"})


@router.post("/objects/{object_id}/like")
def like_object(
    object_id: int,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    """#2914: only objects the caller may see, and only the counter comes back
    (it used to return the full object incl. ai_context_metadata, paths, GPS)."""
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        _check_media_access(obj, current_user, db)
    except HTTPException:
        raise HTTPException(status_code=404, detail="Not found")
    obj.likes = (obj.likes or 0) + 1
    db.commit()
    return {"id": obj.id, "likes": obj.likes}


# #5585: bindings that make a person the holder of an object although another
# account (system@api behind the gateway) owns the row: the binding at upload
# and the backfill for files of the person's own agents. Shares never count.
BESITZ_VIA = ("upload", "nachtrag-5585")


def _person_besitzt(object_id: int, user, db: Session) -> bool:
    """True when `user` is a person bound to the object as its holder (#5585)."""
    if user is None or getattr(user, "id", None) is None:
        return False
    if (getattr(user, "email", "") or "").lower().endswith("@api"):
        return False  # machine accounts are never persons
    from models import MediaGrant
    return (db.query(MediaGrant.id)
            .filter(MediaGrant.object_id == object_id,
                    MediaGrant.scope == f"cloud-user:{int(user.id)}",
                    MediaGrant.granted_via.in_(BESITZ_VIA))
            .first() is not None)


def _perform_delete(object_id: int, db: Session, owner_user_id: int, is_admin: bool = False,
                    user=None) -> dict:
    """Internal function to perform object deletion with cascade.

    #5585: besides the owner and an admin, a person bound as holder (BESITZ_VIA)
    may delete, e.g. the human owner of the agent that uploaded the file."""
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    if not obj or (obj.owner_user_id != owner_user_id and not is_admin
                   and not _person_besitzt(object_id, user, db)):
        raise HTTPException(status_code=404, detail="Not found or forbidden")

    # Cancel Mac transcoding job if exists
    if obj.metadata_json and 'mac_job_id' in obj.metadata_json:
        mac_job_id = obj.metadata_json['mac_job_id']
        print(f"--- Attempting to cancel Mac transcoding job: {mac_job_id}")
        try:
            from mac_transcoding_client import mac_transcoding_client
            if mac_transcoding_client.is_available():
                success = mac_transcoding_client.cancel_job(mac_job_id)
                if success:
                    print(f"--- Successfully canceled Mac job: {mac_job_id}")
                else:
                    print(f"--- WARNING: Failed to cancel Mac job: {mac_job_id} (may already be finished)")
            else:
                print(f"--- WARNING: Mac API not available to cancel job: {mac_job_id}")
        except Exception as e:
            print(f"--- ERROR: Could not cancel Mac job {mac_job_id}: {e}")

    # Remove from local transcoding queue if present
    try:
        transcode_queue = Path("/var/log/transcode_queue.txt")
        if transcode_queue.exists():
            with open(transcode_queue, 'r') as f:
                lines = f.readlines()
            # Filter out lines containing this object's path
            filtered_lines = [line for line in lines if obj.object_key not in line]
            if len(filtered_lines) < len(lines):
                with open(transcode_queue, 'w') as f:
                    f.writelines(filtered_lines)
                print(f"--- Removed {obj.object_key} from local transcoding queue")
    except Exception as e:
        print(f"Error cleaning transcoding queue: {e}")

    # CASCADE DELETE: Find and delete all linked child objects
    # #2915: link_id children of the same owner and tenant only. Anyone could
    # set link_id=<foreign id> on their own upload; the reverse direction (a
    # foreign child of my object) must not be deleted with mine either.
    linked_children = db.query(StorageObject).filter(
        StorageObject.link_id == str(obj.id),
        StorageObject.owner_user_id == obj.owner_user_id,
        StorageObject.tenant_id == obj.tenant_id,
    ).all()

    if linked_children:
        print(f"🔗 Found {len(linked_children)} linked child objects for object {obj.id}")

        for child in linked_children:
            try:
                # Delete child's embedding from tenant-specific collection
                from knowledge_graph.vector_store import get_vector_store
                child_tenant_store = get_vector_store(tenant_id=child.tenant_id)
                child_tenant_store.delete_embedding(child.id)
                print(f"  🗑️  Deleted embedding for child object {child.id}")
            except Exception as e:
                print(f"  ⚠️  Warning: Could not delete embedding for child {child.id}: {e}")

            try:
                # Delete child's physical file and all derived assets (if not external)
                if child.storage_mode != "external":
                    generic_storage.delete(child.object_key, child.tenant_id)
                print(f"  🗑️  Deleted child storage object {child.id}")
            except Exception as e:
                print(f"  ⚠️  Warning: Could not delete file for child {child.id}: {e}")

            # Delete child from DB
            db.delete(child)

        db.commit()
        print(f"✅ Cascade deleted {len(linked_children)} child objects")

    # Delete embedding from Knowledge Graph (tenant-specific collection)
    try:
        from knowledge_graph.vector_store import get_vector_store
        obj_tenant_store = get_vector_store(tenant_id=obj.tenant_id)
        obj_tenant_store.delete_embedding(obj.id)
        print(f"🗑️  Deleted embedding for storage object {obj.id}")
    except Exception as e:
        print(f"Warning: Could not delete embedding for object {obj.id}: {e}")

    # Delete pending async tasks referencing this object
    try:
        deleted_tasks = db.query(AsyncTask).filter(AsyncTask.object_id == obj.id).delete(synchronize_session=False)
        if deleted_tasks:
            print(f"🗑️  Deleted {deleted_tasks} async task(s) for object {obj.id}")
    except Exception as e:
        print(f"Warning: Could not delete async tasks for object {obj.id}: {e}")

    # Delete physical file and all derived assets (only if not external/reference mode)
    # This will delete: original file, thumbnails, webview versions, and HLS directories
    if obj.storage_mode not in ["external", "reference"]:
        generic_storage.delete(obj.object_key, obj.tenant_id)
    db.delete(obj)
    db.commit()

    # Cross-service ref cleanup: notify artrack-api so it can sweep its
    # denormalized storage refs (media_files, waypoint metadata, track JSON
    # lists). Without this, artrack waypoints end up with dangling 100822-
    # style refs that surface as 404s in consuming apps. Fire-and-forget on
    # a thread so the storage delete returns immediately and isn't blocked
    # by artrack downtime — worst case artrack stays out-of-sync until
    # someone runs the manual cleanup script.
    _notify_artrack_storage_deleted(object_id)

    return {"message": "deleted", "cascade_deleted": len(linked_children) if linked_children else 0}


def _notify_artrack_storage_deleted(object_id: int) -> None:
    """POST to artrack-api's cascade-cleanup endpoint. Non-blocking, best-effort."""
    import os
    import threading
    import urllib.request
    import json as _json

    artrack_url = os.getenv("ARTRACK_API_URL", "https://api-artrack.arkturian.com")
    # #3969: no built-in fallback. Without a configured key there is nothing to send.
    api_key = os.getenv("ARTRACK_API_KEY") or os.getenv("X_API_KEY")
    if not api_key:
        print(f"⚠️  artrack cleanup-refs for {object_id} skipped: ARTRACK_API_KEY unset", flush=True)
        return
    url = f"{artrack_url}/admin/storage/{object_id}/cleanup-refs"

    def _fire():
        try:
            req = urllib.request.Request(url, method="POST", data=b"")
            req.add_header("X-API-KEY", api_key)
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=5) as r:
                resp = _json.loads(r.read())
                summary = resp.get("refs_cleaned", {})
                total = sum(v for v in summary.values() if isinstance(v, int))
                if total:
                    print(f"🔁 artrack ref-cleanup for {object_id}: {summary}")
        except Exception as e:  # noqa: BLE001
            # Non-fatal — log and move on. Manual cleanup script still works.
            print(f"⚠️  artrack ref-cleanup notification failed for {object_id}: {e}")

    threading.Thread(target=_fire, daemon=True, name=f"artrack-cleanup-{object_id}").start()


def _clean_tenant_objects(
    db: Session,
    tenant_id: str,
    current_user: User,
    *,
    batch_size: int = 100,
    dry_run: bool = False,
) -> dict:
    """Iteratively delete all storage objects for a tenant using the robust single-object delete path."""
    if batch_size <= 0:
        batch_size = 100

    total_objects = db.query(func.count(StorageObject.id)).filter(StorageObject.tenant_id == tenant_id).scalar() or 0

    if dry_run:
        sample_ids = [
            row[0]
            for row in (
                db.query(StorageObject.id)
                .filter(StorageObject.tenant_id == tenant_id)
                .order_by(StorageObject.id)
                .limit(min(batch_size, 20))
                .all()
            )
        ]
        return {
            "tenant_id": tenant_id,
            "dry_run": True,
            "total_objects": total_objects,
            "sample_ids": sample_ids,
            "message": "Dry run complete. No data was deleted.",
        }

    deleted = 0
    errors = []

    while True:
        ids = [
            row[0]
            for row in (
                db.query(StorageObject.id)
                .filter(StorageObject.tenant_id == tenant_id)
                .order_by(StorageObject.id)
                .limit(batch_size)
                .all()
            )
        ]

        if not ids:
            break

        deleted_this_batch = 0
        for object_id in ids:
            try:
                _perform_delete(object_id, db, current_user.id, is_admin=True)
                deleted += 1
                deleted_this_batch += 1
            except HTTPException as exc:
                db.rollback()
                errors.append({"object_id": object_id, "error": exc.detail})
            except Exception as exc:
                db.rollback()
                errors.append({"object_id": object_id, "error": str(exc)})

        if deleted_this_batch == 0:
            # Avoid infinite loop if nothing could be deleted (likely due to constraints)
            break

        # Refresh session state before next batch
        db.expire_all()

    remaining = db.query(func.count(StorageObject.id)).filter(StorageObject.tenant_id == tenant_id).scalar() or 0

    return {
        "tenant_id": tenant_id,
        "dry_run": False,
        "total_objects_before": total_objects,
        "deleted": deleted,
        "remaining": remaining,
        "errors": errors[:20],
    }


@router.delete("/{object_id}")
def delete_object(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete storage object (legacy path without /objects/)."""
    is_admin = _is_privileged_admin(current_user, db)
    return _perform_delete(object_id, db, current_user.id, is_admin, user=current_user)


@router.delete("/objects/{object_id}")
def delete_object_alt(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete storage object (intuitive path with /objects/)."""
    is_admin = _is_privileged_admin(current_user, db)
    return _perform_delete(object_id, db, current_user.id, is_admin, user=current_user)


class StorageObjectUpdate(BaseModel):
    is_public: Optional[bool] = None
    context: Optional[str] = None
    collection_id: Optional[str] = None
    link_id: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    ai_safety_rating: Optional[str] = None
    metadata_json: Optional[dict] = None
    original_filename: Optional[str] = None
    # TTL — set to null to make object permanent, or to a future datetime to schedule expiry
    expires_at: Optional[datetime] = None
    # Enhanced AI metadata fields
    ai_title: Optional[str] = None
    ai_subtitle: Optional[str] = None
    ai_tags: Optional[list] = None
    ai_collections: Optional[list] = None
    ai_context_metadata: Optional[dict] = None  # ADDED: Debug info (prompt, response, etc.)
    safety_info: Optional[dict] = None
    visibility_level: Optional[str] = None  # #3329: personal | intern | null (clear); is_public=true lifts it


@router.post("/objects/{object_id}/replace-image", response_model=StorageObjectResponse)
async def replace_object_image(
    object_id: int,
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """Replace an object's image bytes IN PLACE (e.g. from the editor: rotate/crop)
    targeting the exact object by id — not the fragile filename+owner reuse path.

    Preserves ALL DB metadata (latitude/longitude, title, description, collection,
    ai_*); only the file + dimensions/checksum change. So a re-encoded edit — whose
    canvas export has no EXIF — keeps its stored GPS etc. Clears stale derivative
    caches so the new bytes are served everywhere immediately."""
    # Looked up by id alone and gated only by trust_level == "admin" until
    # 2026-09-22 — every tenant key carries that flag, so any public-bundle key
    # could overwrite the bytes of ANY object in ANY tenant. Now the caller must
    # own the object inside its own tenant, or be a real admin (not a tenant
    # key, not the public default master). 404 rather than 403 for foreign
    # objects: no confirmation that the id exists elsewhere.
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    privileged = _is_privileged_admin(current_user, db) and not _is_public_default_master(current_user)
    if not obj or (not privileged and (obj.tenant_id != tenant_id or obj.owner_user_id != current_user.id)):
        raise HTTPException(status_code=404, detail="Not found")
    _refuse_encrypted(obj)
    await _privat_ersetzen_pruefen(db, current_user, obj)
    data = await file.read()
    is_image = (
        data[:3] == b"\xff\xd8\xff"            # JPEG
        or data[:8] == b"\x89PNG\r\n\x1a\n"    # PNG
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")  # WebP
    )
    if not is_image:
        raise HTTPException(status_code=415, detail="replace-image expects a JPEG/PNG/WebP")
    from storage.domain import update_file_and_record
    await update_file_and_record(db, storage_obj=obj, data=data, context=None)
    print(f"✏️  replace-image {object_id} ({len(data)} bytes) — metadata preserved")
    _resp = StorageObjectResponse.from_orm(obj)
    _hydrate_storage_urls(_resp, obj, request)
    return _resp


@router.patch("/objects/{object_id}", response_model=StorageObjectResponse)
async def update_object_metadata(
    object_id: int,
    payload: StorageObjectUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj or (obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db)):
        raise HTTPException(status_code=404, detail="Not found or forbidden")

    update_data = payload.dict(exclude_unset=True)
    if "collection_id" in update_data:
        _sammlung_ziel(request, db, update_data.get("collection_id"))  # #5611: no moving in

    # #2915: the safety verdict is set by the pipeline, not by the uploader.
    # Writing ai_safety_rating="safe" or a new safety_info lifted a 451
    # quarantine on one's own flagged file. Operators may still correct it.
    _SAFETY_FIELDS = ("ai_safety_rating", "safety_info")
    if any(f in update_data for f in _SAFETY_FIELDS) and not (
        _is_privileged_admin(current_user, db) and not _is_public_default_master(current_user)
    ):
        raise HTTPException(
            status_code=403,
            detail={"error": "safety fields are set by the safety pipeline", "code": "safety_fields_read_only"},
        )

    # AP 2.6: private_media is a one-way flag, as at upload. metadata_json is
    # replaced wholesale here, so a PATCH without the key (or with it false)
    # used to lift the confidentiality gate in _check_quarantine — the public
    # default master owns most objects and could do exactly that. Setting it is
    # allowed; clearing it is not, for anyone. Omitting it keeps it.
    _old_md = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
    if "metadata_json" in update_data and _old_md.get("private_media"):
        _new_md = update_data["metadata_json"]
        if isinstance(_new_md, dict) and "private_media" in _new_md and not _new_md.get("private_media"):
            raise HTTPException(
                status_code=403,
                detail={"error": "private_media cannot be removed", "code": "private_media_one_way"},
            )
        _new_md = dict(_new_md) if isinstance(_new_md, dict) else {}
        _new_md["private_media"] = True
        update_data["metadata_json"] = _new_md

    # #7368: earlier share names are server-owned, a PATCH neither sets nor clears them.
    if "metadata_json" in update_data:
        from storage import share_names as _share_names
        update_data["metadata_json"] = _share_names.keep_server_keys(_old_md, update_data["metadata_json"])

    # Check if ai_context_metadata is being updated
    # #3230: encrypted stays private for good; the stored name is a placeholder.
    if getattr(obj, "encrypted", False):
        if update_data.get("is_public"):
            raise HTTPException(status_code=409, detail={
                "error": "encrypted objects cannot be made public", "code": "encrypted_one_way"})
        for _f in ("original_filename", "ai_context_metadata"):
            if _f in update_data:
                raise HTTPException(status_code=409, detail={
                    "error": f"{_f} cannot be changed on an encrypted object", "code": "encrypted_one_way"})
        if "metadata_json" in update_data:
            _md = update_data["metadata_json"]
            if isinstance(_md, dict):
                _md["private_media"] = True
    # #3329: levels personal / intern sit between private and public.
    # visibility_level=null clears the level (the object stays non-public).
    _final_md = update_data["metadata_json"] if isinstance(update_data.get("metadata_json"), dict) else _old_md
    if update_data.get("visibility_level") is not None:
        _lvl = _check_level_request(update_data["visibility_level"])
        if update_data.get("is_public"):
            raise HTTPException(status_code=422, detail={
                "error": "visibility_level and is_public exclude each other", "code": "visibility_conflict"})
        if getattr(obj, "encrypted", False) or _final_md.get("private_media"):
            raise HTTPException(status_code=409, detail={
                "error": "private or encrypted objects take no visibility_level", "code": "visibility_conflict"})
        update_data["visibility_level"] = _lvl
        update_data["is_public"] = False
    elif update_data.get("is_public") and getattr(obj, "visibility_level", None):
        update_data["visibility_level"] = None      # level -> public
    if _final_md.get("private_media") and (getattr(obj, "visibility_level", None) or update_data.get("visibility_level")):
        update_data["visibility_level"] = None      # private_media is stricter and wins
    ai_metadata_updated = "ai_context_metadata" in update_data

    # Track is_public flip from False/None → True. If safety analysis wasn't
    # completed before, we must re-queue it now so the quarantine gate can
    # actually evaluate the content. Otherwise the toggle would expose
    # `is_public=True` objects with stale or absent safety metadata.
    going_public = (
        "is_public" in update_data
        and bool(update_data["is_public"])
        and not bool(obj.is_public)
    )
    # #3329 (c): an image/video goes public only through the abuse check.
    want_public_checked = going_public and _abuse.needs_check(obj)
    if want_public_checked:
        update_data.pop("is_public")
        going_public = False
    needs_safety_recheck = going_public and obj.ai_safety_status != "completed"

    for key, value in update_data.items():
        setattr(obj, key, value)

    if needs_safety_recheck:
        # Force the quarantine gate to block until the new analysis completes
        # (#6777: not for kinds without one, they would stay blocked forever).
        from storage.service import status_awaiting_check
        obj.ai_safety_status = status_awaiting_check(obj)

    db.commit()
    db.refresh(obj)

    if want_public_checked:
        await _abuse.request_public(db, obj, "patch_public")
    elif going_public:
        _abuse.shadow_soon(obj, "patch_public")

    if needs_safety_recheck:
        try:
            from storage.service import enqueue_ai_safety_and_transcoding
            print(f"🛡️ PATCH is_public→True triggered safety re-check for object {obj.id}")
            await enqueue_ai_safety_and_transcoding(obj, db=db, ai_mode="safety")
        except Exception as e:
            print(f"⚠️ PATCH safety re-check enqueue failed for {obj.id}: {e}")

    # CRITICAL: Trigger Knowledge Graph Pipeline if AI metadata was updated
    # This ensures async worker path creates embeddings and extracts images
    if ai_metadata_updated and obj.ai_context_metadata:
        try:
            import sys
            from knowledge_graph.pipeline import kg_pipeline

            print(f"🎯 PATCH triggered KG Pipeline for object {obj.id}", file=sys.stderr, flush=True)
            kg_entry = await kg_pipeline.process_storage_object(obj, db)

            if kg_entry:
                print(f"✅ KG Pipeline completed for object {obj.id}", file=sys.stderr, flush=True)
            else:
                print(f"⚠️ KG Pipeline returned None for object {obj.id}", file=sys.stderr, flush=True)
        except Exception as kg_error:
            # Don't fail the PATCH request if KG processing fails
            print(f"❌ KG Pipeline failed for object {obj.id}: {kg_error}", file=sys.stderr, flush=True)
            import traceback
            traceback.print_exc()

    _resp = StorageObjectResponse.from_orm(obj)
    _hydrate_storage_urls(_resp, obj, request)
    return _resp


@router.post("/objects/{object_id}/embed", response_model=StorageObjectResponse)
async def create_embedding_for_object(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Create or refresh the knowledge graph embedding for a storage object.

    Requires access to the object. Safe to call multiple times; replaces prior embedding.
    """
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    _refuse_encrypted(obj)
    if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        from knowledge_graph.pipeline import kg_pipeline
        kg_entry = await kg_pipeline.process_storage_object(obj, db)
        if not kg_entry:
            # Return 202 to indicate accepted but nothing created (e.g., no embeddable text)
            return StorageObjectResponse.from_orm(obj)
        return StorageObjectResponse.from_orm(obj)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Embedding failed: {str(e)}")


@router.get("/objects/{object_id}/processing-status")
async def get_processing_status(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Get real-time processing status for AI analysis.
    Shows chunking progress, current stage, timing info.
    """
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Forbidden")

    # Read status from file system
    import os
    import json
    from pathlib import Path

    from storage.ai_status import ai_status_dir  # #3243
    status_dir = ai_status_dir(object_id)
    status_file = status_dir / "progress.json"
    error_file = status_dir / "error.log"

    status = {
        "object_id": object_id,
        "filename": obj.original_filename,
        "status": "unknown",
        "stage": None,
        "progress": None,
        "details": {},
        "error": None,
        "started_at": None,
        "updated_at": None
    }

    # Check if completed
    if obj.ai_title:
        status["status"] = "completed"
        status["stage"] = "finished"
        status["details"] = {
            "embeddings_created": len(obj.ai_context_metadata.get("embedding_info", {}).get("embeddingsList", [])) if obj.ai_context_metadata else 0,
            "mode": obj.ai_context_metadata.get("mode") if obj.ai_context_metadata else None,
            "chunks": obj.ai_context_metadata.get("embedding_info", {}).get("metadata", {}).get("chunks_processed") if obj.ai_context_metadata else None
        }
        return status

    # Check for errors
    if error_file.exists():
        status["status"] = "failed"
        status["error"] = error_file.read_text()[:500]  # First 500 chars
        return status

    # Check for active processing
    if status_file.exists():
        try:
            progress_data = json.loads(status_file.read_text())
            status.update(progress_data)
            status["status"] = "processing"
        except Exception as e:
            status["status"] = "processing"
            status["details"]["read_error"] = str(e)
    elif status_dir.exists():
        # Directory exists but no progress file yet
        status["status"] = "queued"
        status["stage"] = "initializing"
    else:
        # No status directory - either queued or not started
        status["status"] = "queued"
        status["stage"] = "waiting"

    return status


@router.put("/files/{object_id}", response_model=StorageObjectResponse)
async def replace_file(
    object_id: int,
    request: Request,
    file: UploadFile = File(...),
    hls: bool = Form(True, description="False: no HLS stream is built for a replaced video. "
                                       "409 hls_vorhanden if the object has one or gets one."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id),
):
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    if not obj or (obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db)):
        raise HTTPException(status_code=404, detail="Not found or forbidden")
    await _privat_ersetzen_pruefen(db, current_user, obj)
    if not hls:
        from storage.transcoding_helper import has_or_gets_stream
        if has_or_gets_stream(obj):
            # It would go on showing the old film (#6934). Nothing is written yet.
            raise HTTPException(status_code=409, detail={
                "error": "this object has a stream or one is being built; replace it without hls=false",
                "code": "hls_vorhanden"})

    data = await file.read()
    if getattr(obj, "encrypted", False):
        # #3230: owner only (no operator), fresh DEK, name kept, no analysis.
        if obj.owner_user_id != current_user.id or _is_public_default_master(current_user):
            raise HTTPException(status_code=404, detail="Not found or forbidden")
        from storage.encryption import EncryptionError
        try:
            updated_obj = await update_file_and_record(db, storage_obj=obj, data=data)
        except EncryptionError as exc:
            raise _encryption_http_error(exc)
        return _hydrate_encrypted_response(StorageObjectResponse.from_orm(updated_obj), updated_obj, request)
    # #6934 M1: hls=false is kept on the object, so no later path (backlog,
    # PATCH is_public, a changed reference) builds the stream after all. It is
    # set before the write, so the commit that stores the new bytes carries it
    # (ReviewCodex round 2: a backlog run between two commits queued the video).
    # A replace without hls=false lifts it again before queuing.
    from storage.transcoding_helper import OHNE_STREAM
    if (obj.mime_type or "").lower().startswith("video/"):
        if not hls:
            obj.transcoding_status = OHNE_STREAM
            obj.transcoding_error = None
        elif obj.transcoding_status == OHNE_STREAM:
            obj.transcoding_status = None
    updated_obj = await update_file_and_record(db, storage_obj=obj, data=data)
    updated_obj.original_filename = file.filename or updated_obj.original_filename

    # File content has changed → existing safety verdict is no longer valid.
    # Reset to "pending" so the quarantine logic treats the asset as untrusted
    # until the freshly-enqueued analysis completes. Without this, a caller
    # could upload a safe image, get past safety, then PUT-replace with unsafe.
    # Kinds without a check (3D, PDF, ...) get no "pending", nothing would lift it (#6777).
    from storage.service import status_awaiting_check
    updated_obj.ai_safety_rating = None
    updated_obj.ai_safety_status = status_awaiting_check(updated_obj)
    updated_obj.safety_info = None
    updated_obj.ai_danger_potential = None
    db.commit()
    db.refresh(updated_obj)

    # Re-enqueue AI safety + transcoding for the new bytes. Default ai_mode is
    # 'safety' (cheap haiku check) — callers wanting deeper analysis must use
    # /storage/objects/{id}/analyze explicitly afterwards.
    try:
        from storage.service import enqueue_ai_safety_and_transcoding
        # The status was just reset to 'pending', so SOMETHING must resolve it
        # or the object stays blocked for anonymous readers forever:
        #   - markup/config: the free bypass inside enqueue_* marks it completed
        #     (now independent of ai_mode);
        #   - public media: a real safety check — the bytes changed while the
        #     object is exposed, exactly the case the quarantine exists for;
        #   - private media: nothing now (no cost); PATCH is_public→true
        #     re-checks because the status is not 'completed'.
        # Hardcoding "safety" for every replace billed a plain document save
        # (2026-08-07); hardcoding "none" left public objects stuck (2026-09-10).
        replace_mode = "safety" if updated_obj.is_public else "none"
        await enqueue_ai_safety_and_transcoding(updated_obj, db=db, ai_mode=replace_mode, transcode=hls)
    except Exception as e:
        print(f"⚠️ PUT /files re-enqueue failed for {updated_obj.id}: {e}")

    # Auto-trigger AI analysis for CSV files to enable differential updates.
    # Restricted to ACTUAL csv: the condition used to include text/plain, and
    # libmagic reports markdown as text/plain — so saving a presentation
    # document ran a synchronous Gemini call plus an OpenAI embedding inline,
    # ~42 s and real API cost for a plain save (3DPresenter E2E, 2026-08-07).
    # A save must be a deterministic blob replace; analysis belongs in the
    # async pipeline, requested explicitly.
    if updated_obj.mime_type and "csv" in updated_obj.mime_type.lower():
        try:
            print(f"🔄 Auto-triggering differential update for CSV file: {updated_obj.id}")

            # Run AI analysis
            analysis_result = await analyze_content(data, updated_obj.mime_type, context=None)

            # Save AI analysis results to database
            updated_obj.ai_category = analysis_result.get("category")
            updated_obj.ai_danger_potential = analysis_result.get("danger_potential")
            if "safety_info" in analysis_result:
                updated_obj.safety_info = analysis_result.get("safety_info")
                safety_info = analysis_result.get("safety_info", {})
                updated_obj.ai_safety_rating = "safe" if safety_info.get("isSafe", True) else "unsafe"
            updated_obj.ai_title = analysis_result.get("ai_title")
            updated_obj.ai_subtitle = analysis_result.get("ai_subtitle")
            updated_obj.ai_tags = analysis_result.get("ai_tags", [])
            updated_obj.ai_collections = analysis_result.get("ai_collections", [])

            # Store extracted tags and embedding info for Knowledge Graph
            if "extracted_tags" in analysis_result or "embedding_info" in analysis_result:
                context_meta = updated_obj.ai_context_metadata.copy() if updated_obj.ai_context_metadata else {}
                context_meta["extracted_tags"] = analysis_result.get("extracted_tags", {})
                context_meta["embedding_info"] = analysis_result.get("embedding_info", {})
                context_meta["mode"] = analysis_result.get("mode", "")
                context_meta["prompt"] = analysis_result.get("prompt", "")
                context_meta["response"] = analysis_result.get("ai_response", "")
                updated_obj.ai_context_metadata = context_meta

            db.commit()
            db.refresh(updated_obj)

            # Trigger Knowledge Graph Pipeline (handles differential update)
            from knowledge_graph.pipeline import kg_pipeline
            kg_entry = await kg_pipeline.process_storage_object(updated_obj, db)

            if kg_entry:
                print(f"✅ Differential update completed for CSV file: {updated_obj.id}")
            else:
                print(f"⚠️  KG Pipeline returned None for object {updated_obj.id}")

        except Exception as e:
            # Don't fail the upload if analysis fails - just log it
            print(f"❌ Auto-analysis failed (non-fatal): {e}")
            import traceback
            traceback.print_exc()

    _resp = StorageObjectResponse.from_orm(updated_obj)
    _hydrate_storage_urls(_resp, updated_obj, request)
    return _resp


# ============================================================================
# ASYNC KNOWLEDGE GRAPH PIPELINE ENDPOINTS
# ============================================================================

@router.post("/analyze-async/{object_id}")
async def analyze_async(
    object_id: int,
    request: Request,
    mode: str = "quality",  # "fast" or "quality"
    ai_tasks: Optional[str] = Query(None, description="CSV/JSON list: safety,vision,product,embedding,kg,notify"),
    ai_vision_mode: Optional[str] = Query(None, description="auto|generic|product"),
    ai_context_role: Optional[str] = Query(None, description="product|lifestyle|doc|other"),
    ai_context_text: Optional[str] = Query(None, description="Optional free-text context for AI"),
    ai_metadata: Optional[str] = Query(None, description="JSON with domain metadata (e.g., brand, model, specs, features)"),
    trim_before_analysis: bool = Query(False, description="If true, crop transparent/empty borders before AI analysis."),
    trim_delivery_default: bool = Query(False, description="If true, prefer delivering trimmed media variants by default."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Trigger async AI analysis and knowledge graph building for a storage object.

    This endpoint starts async processing and returns immediately with a task ID.
    Use GET /storage/tasks/{task_id} to check progress.

    Modes:
    - fast: Single flash model for everything (quick results)
    - quality: Flash for safety check, Pro with thinking for embeddings (best results)
    """
    # Get storage object
    storage_obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()

    if not storage_obj:
        raise HTTPException(status_code=404, detail="Storage object not found")
    _refuse_encrypted(storage_obj)

    # Check permissions
    if storage_obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Forbidden")
    _ki_recht.pruefen(request, db, verlangt=True)  # #4763

    # Prepare context overrides (metadata, descriptions, etc.)
    context_overrides: Dict[str, Any] = {}
    metadata_payload: Optional[Dict[str, Any]] = None

    if ai_metadata:
        try:
            metadata_payload = json.loads(ai_metadata)
            if isinstance(metadata_payload, dict):
                context_overrides["metadata"] = metadata_payload
        except Exception:
            metadata_payload = None

    if ai_context_text:
        context_overrides["context_text"] = ai_context_text

    # Persist metadata/context for future synchronous runs
    if context_overrides:
        context_meta = storage_obj.ai_context_metadata.copy() if storage_obj.ai_context_metadata else {}

        if "metadata" in context_overrides and isinstance(context_overrides["metadata"], dict):
            existing_meta = context_meta.get("metadata")
            if isinstance(existing_meta, dict):
                existing_meta.update(context_overrides["metadata"])
            else:
                context_meta["metadata"] = context_overrides["metadata"]

        if "context_text" in context_overrides:
            context_meta["context_text"] = context_overrides["context_text"]

        storage_obj.ai_context_metadata = context_meta
        db.commit()
        db.refresh(storage_obj)

    # Start async task
    from storage.async_pipeline import pipeline_manager

    task_id = await pipeline_manager.start_task(
        object_id=object_id,
        mode=mode,
        db=db,
        ai_tasks_str=ai_tasks,
        vision_mode=ai_vision_mode,
        context_role=ai_context_role,
        context_overrides=context_overrides if context_overrides else None,
        trim_before_analysis=trim_before_analysis,
        trim_delivery_default=trim_delivery_default,
    )

    return {
        "task_id": task_id,
        "object_id": object_id,
        "mode": mode,
        "status": "queued",
        "message": "Processing started. Use GET /storage/tasks/{task_id} to check status."
    }


@router.get("/tasks/{task_id}")
async def get_task_status(
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
):
    """
    Get status of an async processing task.

    Returns task info including:
    - status: queued, processing, completed, failed
    - progress: 0-100
    - current_phase: which phase is currently running
    - result: final results when completed
    - error: error message if failed
    """
    from storage.async_pipeline import pipeline_manager

    task_info = pipeline_manager.get_task_status(task_id, db)

    if not task_info:
        raise HTTPException(status_code=404, detail="Task not found")
    # #2915: only tasks of the caller's own objects (operators see all).
    if not _is_privileged_admin(current_user, db):
        _oid = task_info.get("object_id") if isinstance(task_info, dict) else None
        _obj = db.query(StorageObject).filter(StorageObject.id == _oid).first() if _oid else None
        if not _obj or _obj.owner_user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Task not found")

    return task_info


@router.get("/tasks")
async def list_tasks(
    limit: int = 100,
    object_id: int = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    api_key_header: str = Security(_APIKeyHeader(name="X-API-KEY", auto_error=True)),
):
    """
    List all async processing tasks (most recent first).

    Optional query parameters:
    - object_id: Filter tasks for a specific storage object

    Useful for monitoring and debugging.
    """
    from storage.async_pipeline import pipeline_manager

    tasks = pipeline_manager.get_all_tasks(db, limit=limit, object_id=object_id)
    # #2915: non-operators see only tasks of their own objects.
    if not _is_privileged_admin(current_user, db):
        _ids = {t.get("object_id") for t in tasks if isinstance(t, dict) and t.get("object_id")}
        _own = {
            oid for (oid,) in db.query(StorageObject.id)
            .filter(StorageObject.id.in_(_ids), StorageObject.owner_user_id == current_user.id)
            .all()
        } if _ids else set()
        tasks = [t for t in tasks if isinstance(t, dict) and t.get("object_id") in _own]

    return {
        "tasks": tasks,
        "count": len(tasks)
    }


@router.get("/objects/{object_id}/embedding-text")
async def get_embedding_text(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id)
):
    """Get the current embedding text for a storage object."""
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()
    
    if not obj:
        raise HTTPException(status_code=404, detail="Object not found")
    try:
        _check_media_access(obj, current_user, db)  # #2915
    except HTTPException:
        raise HTTPException(status_code=404, detail="Object not found")
    
    metadata = obj.ai_context_metadata or {}
    embedding_info = metadata.get("embedding_info", {})
    embedding_text = embedding_info.get("embeddingText", "")
    searchable_fields = embedding_info.get("searchableFields", [])
    
    return {
        "object_id": obj.id,
        "title": obj.title,
        "embedding_text": embedding_text,
        "searchable_fields": searchable_fields,
        "char_count": len(embedding_text)
    }


@router.get("/objects/{object_id}/annotations")
async def get_object_annotations(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id)
):
    """Return product annotations (anchor points) for an object if available."""
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()

    if not obj:
        raise HTTPException(status_code=404, detail="Object not found")

    if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=403, detail="Forbidden")

    metadata = obj.ai_context_metadata or {}
    embedding_info = metadata.get("embedding_info", {}) or {}
    meta = embedding_info.get("metadata", {}) or {}

    annotations = meta.get("annotations", [])
    image_space = meta.get("imageSpace", "relative")
    vision_mode = meta.get("vision_mode", None)

    return {
        "object_id": object_id,
        "annotations": annotations,
        "imageSpace": image_space,
        "vision_mode": vision_mode,
        "updated_at": obj.updated_at.isoformat() if obj.updated_at else None
    }


@router.put("/objects/{object_id}/embedding-text")
async def update_embedding_text(
    object_id: int,
    request: dict,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Update the embedding text and regenerate the Knowledge Graph embedding.
    
    Request body:
    {
        "embedding_text": "New descriptive text for semantic search..."
    }
    """
    from knowledge_graph.embedding_service import embedding_service
    from knowledge_graph.vector_store import get_vector_store
    from knowledge_graph.models import EmbeddingVector

    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.tenant_id == tenant_id
    ).first()

    if not obj:
        raise HTTPException(status_code=404, detail="Object not found")
    # #2915: rewriting the search embedding is an owner/operator action.
    if obj.owner_user_id != current_user.id and not _is_privileged_admin(current_user, db):
        raise HTTPException(status_code=404, detail="Object not found")

    new_text = request.get("embedding_text", "").strip()

    if not new_text:
        raise HTTPException(status_code=400, detail="embedding_text cannot be empty")

    # Update embedding text in ai_context_metadata
    if obj.ai_context_metadata is None:
        obj.ai_context_metadata = {}

    if "embedding_info" not in obj.ai_context_metadata:
        obj.ai_context_metadata["embedding_info"] = {}

    old_text = obj.ai_context_metadata.get("embedding_info", {}).get("embeddingText", "")
    obj.ai_context_metadata["embedding_info"]["embeddingText"] = new_text

    # Mark as modified for SQLAlchemy JSONB tracking
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(obj, "ai_context_metadata")

    db.commit()

    # Snapshot plain values for the background task: after db.commit() +
    # request teardown the ORM instance is expired/detached, so attribute
    # access inside the task would raise DetachedInstanceError.
    _obj_id = obj.id
    _obj_title = obj.title
    _obj_category = obj.ai_category
    _obj_tags = obj.ai_tags or []

    # Regenerate embedding in background
    async def regenerate_embedding_task():
        """Background task to regenerate embedding in tenant-specific collection."""
        try:
            # Get tenant-specific vector store
            tenant_vector_store = get_vector_store(tenant_id=tenant_id)

            # Generate new embedding vector
            vector = await embedding_service.generate_embedding(new_text)

            # Create EmbeddingVector model
            embedding = EmbeddingVector(
                object_id=_obj_id,
                vector=vector,
                embedding_text=new_text,
                metadata={
                    "object_id": _obj_id,
                    "tenant_id": tenant_id,
                    "title": _obj_title,
                    "ai_category": _obj_category,
                    "ai_tags": _obj_tags
                }
            )

            # Upsert into tenant-specific Chroma collection
            tenant_vector_store.upsert_embedding(embedding)

            # flush=True: gunicorn buffers stdout — without it, background-task
            # outcomes (incl. the ❌ path) never surface in the journal, which is
            # how the storage_object_id TypeError stayed invisible for months.
            print(f"✅ [Embedding Update] Object {_obj_id}: Updated {len(vector)}-dim vector in Knowledge Graph", flush=True)
        except Exception as e:
            print(f"❌ [Embedding Update] Object {_obj_id}: Failed to regenerate - {e}", flush=True)
            import traceback
            traceback.print_exc()
    
    background_tasks.add_task(regenerate_embedding_task)
    
    return {
        "object_id": obj.id,
        "status": "updated",
        "old_text_length": len(old_text),
        "new_text_length": len(new_text),
        "embedding_status": "regenerating_in_background",
        "message": "Embedding text updated. Knowledge Graph embedding is being regenerated."
    }


@router.get("/objects/{object_id}/public", response_model=StorageObjectResponse)
def get_public_object(
    object_id: int,
    db: Session = Depends(get_db),
):
    """
    Get public storage object WITHOUT tenant filtering.
    
    This endpoint is for public proxies and does NOT enforce tenant isolation.
    Only returns objects where is_public=True.
    
    Use this for:
    - Public proxy access (share.arkturian.com/proxy.php)
    - Public embed links
    - Open API access
    """
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.is_public == True  # Only public objects
    ).first()
    _md = obj.metadata_json if obj is not None and isinstance(obj.metadata_json, dict) else {}
    if not obj or _md.get("private_media") or getattr(obj, "tombstoned_at", None) is not None or _ist_abgelaufen(obj):
        raise HTTPException(status_code=404, detail="Public object not found")
    
    response_obj = StorageObjectResponse.from_orm(obj)
    response_obj.share_url = build_share_url(obj.id, obj.original_filename, True, obj.checksum)
    return _strip_owner_for_anonymous(response_obj)


_DATA_URI_HARD_CAP = 10 * 1024 * 1024
_RASTER_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}


def _raster_mime_or_none(data: bytes) -> Optional[str]:
    """MIME of a raster image PIL can actually parse, else None (#3032)."""
    try:
        from PIL import Image
        with Image.open(BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            im.verify()
        return _RASTER_MIME.get(fmt)
    except Exception:
        return None


@router.get("/objects/{object_id}/data-uri")
async def get_object_data_uri(
    object_id: int,
    max_size: int = 1024 * 1024,  # 1MB default limit
    db: Session = Depends(get_db),
):
    """
    Get storage object image as Base64 data URI.
    
    Returns the image encoded as a data URI (data:image/png;base64,...)
    that can be embedded directly in HTML/JSON without CSP issues.
    
    Args:
        object_id: Storage object ID
        max_size: Max file size in bytes (default 1MB)
    
    Returns:
        {"data_uri": "data:image/png;base64,...", "size": 12345, "mime_type": "image/png"}
    """
    import httpx
    import base64
    from pathlib import Path
    
    # Get object metadata
    obj = db.query(StorageObject).filter(
        StorageObject.id == object_id,
        StorageObject.is_public == True
    ).first()

    if not obj:
        raise HTTPException(status_code=404, detail="Public object not found")
    _refuse_encrypted(obj)

    # Anonymous-only endpoint (no auth) → strict policy: even pending pubs blocked
    _check_quarantine(obj, current_user=None)
    
    if not obj.external_uri:
        raise HTTPException(status_code=400, detail="Object has no external URI")
    
    # Check cache first
    cache_dir = Path("/tmp/share_proxy_cache")
    cache_file = cache_dir / f"obj_{object_id}"
    meta_file = cache_dir / f"obj_{object_id}.meta"
    
    image_data = None
    mime_type = obj.mime_type or "image/png"
    
    # Try cache
    if cache_file.exists() and meta_file.exists():
        import json
        import time
        
        age = time.time() - cache_file.stat().st_mtime
        if age < 86400:  # 24h TTL
            image_data = cache_file.read_bytes()
            meta = json.loads(meta_file.read_text())
            mime_type = meta.get("mime_type", mime_type)
    
    # #3032 (Befund 107): this fetched obj.external_uri with a plain client
    # and returned whatever came back, base64, to anyone — a full-response
    # SSRF onto loopback and the LAN. Now: the guarded client (public, non-own
    # addresses, ports 80/443, every redirect hop), a hard size cap while
    # streaming, and only a real raster image leaves this route.
    max_size = max(1, min(int(max_size or 0), _DATA_URI_HARD_CAP))
    if not image_data:
        from storage.safe_fetch import OutboundBlocked, safe_async_client
        try:
            async with safe_async_client(timeout=30.0) as client:
                async with client.stream("GET", obj.external_uri) as response:
                    if not response.is_success:
                        raise HTTPException(
                            status_code=502,
                            detail=f"Failed to fetch external image: HTTP {response.status_code}",
                        )
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_size:
                            raise HTTPException(status_code=413, detail=f"Image too large (> {max_size} bytes)")
                    image_data = bytes(buf)
        except OutboundBlocked as exc:
            raise HTTPException(status_code=400, detail={"error": str(exc), "code": "outbound_blocked"})
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Failed to fetch external image")

    if len(image_data) > max_size:
        raise HTTPException(
            status_code=413,
            detail=f"Image too large ({len(image_data)} bytes > {max_size} bytes)"
        )
    mime_type = _raster_mime_or_none(image_data)
    if mime_type is None:
        raise HTTPException(status_code=415, detail={"error": "not a raster image", "code": "not_an_image"})

    # Encode as Base64
    base64_data = base64.b64encode(image_data).decode('ascii')
    data_uri = f"data:{mime_type};base64,{base64_data}"
    
    return {
        "data_uri": data_uri,
        "size": len(image_data),
        "mime_type": mime_type,
        "object_id": object_id
    }


_TRANSCODE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TRANSCODE_ACTIVE_STATES = {"queued", "processing"}


def _transcode_output_roots() -> List[Path]:
    """Directories a transcoding callback may point output_dir into (#2910)."""
    raw = os.getenv(
        "TRANSCODE_CALLBACK_OUTPUT_ROOTS",
        os.pathsep.join(["/var/code/transcoding_work", "/var/lib/transcoding-api/work"]),
    )
    return [Path(p.strip()) for p in raw.split(os.pathsep) if p.strip()]


def _require_transcode_callback_secret(
    x_transcode_callback_secret: Optional[str] = Header(None),
) -> None:
    """Shared secret for /storage/transcode/callback (#2910).

    Fail-closed: without TRANSCODE_CALLBACK_SECRET configured the endpoint is
    disabled. No component in the federation sends this callback today (the
    transcoding API's notify_server() is a no-op), so disabled is the safe
    default rather than an outage.
    """
    expected = os.getenv("TRANSCODE_CALLBACK_SECRET", "")
    if not expected:
        raise HTTPException(status_code=403, detail="transcode_callback_disabled")
    if not x_transcode_callback_secret or not hmac.compare_digest(
        x_transcode_callback_secret.encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail="transcode_callback_secret_invalid")


def _resolve_callback_output_dir(output_dir: str) -> Path:
    """output_dir must be an existing directory strictly below an allowed root."""
    try:
        real = Path(output_dir).resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(status_code=400, detail="output_dir_not_found")
    if not real.is_dir():
        raise HTTPException(status_code=400, detail="output_dir_not_a_directory")
    for root in _transcode_output_roots():
        try:
            root_real = root.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if real != root_real and real.is_relative_to(root_real):
            return real
    raise HTTPException(status_code=403, detail="output_dir_not_allowed")


@router.post("/transcode/callback", dependencies=[Depends(_require_transcode_callback_secret)])
async def transcoding_callback(
    job_id: str = Body(...),
    status: str = Body(...),
    storage_object_id: int = Body(...),
    output_dir: Optional[str] = Body(None),
    error: Optional[str] = Body(None),
    db: Session = Depends(get_db)
):
    """
    Callback endpoint for transcoding API to report job completion.

    #2910: requires X-Transcode-Callback-Secret, accepts only objects that are
    actually being transcoded, copies HLS output only from a directory below
    TRANSCODE_CALLBACK_OUTPUT_ROOTS and never deletes anything outside it.
    """
    if not _TRANSCODE_JOB_ID_RE.fullmatch(job_id or ""):
        raise HTTPException(status_code=400, detail="invalid_job_id")
    if status not in ("completed", "failed", "processing", "queued"):
        raise HTTPException(status_code=400, detail="invalid_status")
    print(f"📨 Transcoding callback: job_id={job_id}, status={status}, storage_object_id={storage_object_id}, output_dir={output_dir}")

    storage_obj = db.query(StorageObject).filter(StorageObject.id == storage_object_id).first()
    if not storage_obj:
        raise HTTPException(status_code=404, detail="Storage object not found")
    if (storage_obj.transcoding_status or "") not in _TRANSCODE_ACTIVE_STATES:
        raise HTTPException(status_code=409, detail="object_not_transcoding")

    temp_output = None
    if status == "completed" and output_dir:
        temp_output = _resolve_callback_output_dir(output_dir)

    try:
        if status == "completed":
            storage_obj.transcoding_status = "completed"
            storage_obj.transcoding_progress = 100
            storage_obj.transcoding_error = None

            if temp_output is not None:
                import shutil
                from sqlalchemy.orm.attributes import flag_modified
                from storage.service import generic_storage

                storage_file_path = generic_storage.absolute_path_for_key(
                    storage_obj.object_key,
                    storage_obj.tenant_id
                )
                original_basename = Path(storage_obj.object_key).stem
                hls_dir = storage_file_path.parent / original_basename

                print(f"📁 Copying HLS files from {temp_output} to {hls_dir}")
                if hls_dir.exists():
                    shutil.rmtree(hls_dir)
                # symlinks=True copies links as links instead of following them
                # out of the output root.
                shutil.copytree(temp_output, hls_dir, symlinks=True)

                tenant_id = storage_obj.tenant_id or "arkturian"
                storage_obj.hls_url = build_hls_url(tenant_id, original_basename)

                # Only the validated output dir itself is removed, never its
                # parent (#2910: rmtree(parent) could wipe /var/lib/storage-api).
                try:
                    shutil.rmtree(temp_output)
                except Exception as cleanup_error:
                    print(f"⚠️  Could not cleanup output dir: {cleanup_error}")

                if not storage_obj.metadata_json:
                    storage_obj.metadata_json = {}
                storage_obj.metadata_json["transcoding_output_dir"] = str(temp_output)
                storage_obj.metadata_json["transcoding_callback_job_id"] = job_id
                flag_modified(storage_obj, "metadata_json")

        elif status == "failed":
            storage_obj.transcoding_status = "failed"
            storage_obj.transcoding_error = (error or "Unknown error")[:2000]
        else:
            storage_obj.transcoding_status = status

        db.commit()
        return {
            "success": True,
            "message": f"Status updated to {status}",
            "storage_object_id": storage_object_id
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        print(f"❌ Callback error: {str(e)}")
        db.rollback()
        raise HTTPException(status_code=500, detail="transcode_callback_failed")


# ---------------------------------------------------------------------------
# Signed read links + media grants (Post 5235, PDF export of private images)
# ---------------------------------------------------------------------------

class SignRequest(BaseModel):
    tenant: str
    scope: str
    ids: List[int]
    ttl: int = 600
    # #3329: the reader's verified tenant memberships, set by cloud-api from
    # the checked identity (agent: its tenant; person: tenants without guest
    # access). Only used with may_sign_intern; absent = no level reads.
    leser_mandanten: Optional[List[str]] = None
    # 7038/I3: opaque session handle of the signer. Links then carry `s` and
    # stop opening once POST /storage/sign/sitzung-ende ended the handle.
    sitzung: Optional[str] = None
    # #7538: the caller signs for one of this person's own agents (cloud-api
    # checked the agent's owner at auth-api). Narrows only: person scope,
    # owned bindings (BESITZ_VIA), no level/tenant reads, never encrypted,
    # and every link gets a log line naming the agent.
    fuer_agent: Optional[str] = None
    # #7538 (Cloud 38027): the agent's tenant. Required with fuer_agent; only
    # objects of that tenant (origin_tenant, else tenant_id) are read.
    agent_mandant: Optional[str] = None


class SitzungEndeRequest(BaseModel):
    sitzung: str


class GrantRequest(BaseModel):
    scope: str


def _key_sign_scopes(row) -> Optional[set]:
    """Exact scopes a signing key is narrowed to, or None when it is not narrowed.

    Only NULL means "not narrowed". Any set value narrows, and a blank or
    comma-only value narrows to nothing: a mistyped restriction fails closed
    instead of silently becoming tenant-wide (review Post 5764)."""
    from storage import scope_rules
    entries = scope_rules.parse_sign_scopes(getattr(row, "sign_scopes", None) if row is not None else None)
    return None if entries is None else set(entries)


def _refuse_reserved_scope(row, *scopes: str) -> None:
    """6689/I2: chat: (and later aufgabe:) belong to one route profile each.
    Every other key gets 403, also one whose sign_scopes is not narrowed."""
    from storage import scope_rules
    for scope in scopes:
        if not scope_rules.key_may_use(row, scope):
            raise HTTPException(status_code=403, detail={"error": f"scopes of kind {scope_rules.scope_kind(scope)!r} are reserved for another key", "code": "scope_reserved"})


def _refuse_scope_outside_key(row, *scopes: str) -> None:
    """A narrowed key manages bindings only inside its own sign_scopes."""
    from storage import scope_rules
    allowed = _key_sign_scopes(row)
    if allowed is None:
        return
    for scope in scopes:
        if not scope_rules.sign_scope_matches(scope, allowed):
            raise HTTPException(status_code=403, detail={"error": "this key is limited to its own scopes", "code": "grant_management_not_allowed"})


def _refuse_scoped_key_for_grant_management(row) -> None:
    """A key narrowed by sign_scopes may sign, nothing else: move/share/unshare/
    lookup name arbitrary scopes and would widen what it can reach (Post 5764)."""
    if _key_sign_scopes(row) is not None:
        raise HTTPException(status_code=403, detail={"error": "this key is limited to signing its own scopes", "code": "grant_management_not_allowed"})


def _presented_tenant_key(request: Request, db: Session):
    from models import TenantAPIKey
    key = (request.headers.get("X-API-KEY") or "").strip()
    if not key:
        return None
    return (
        db.query(TenantAPIKey)
        .filter(TenantAPIKey.api_key == key, TenantAPIKey.is_active.is_(True))
        .one_or_none()
    )


def _require_grant_authority(obj, current_user, request: Request, db: Session) -> str:
    """Owner's real identity or a real admin; returns the audit label.

    "Real identity" means a service key vouching for a verified human via
    X-On-Behalf-Of. A tenant key that happens to own objects does not
    qualify: those keys ship in browser bundles (#799, #2282).
    """
    if _is_privileged_admin(current_user, db):
        # The hardcoded default master is publicly known and is denied
        # private_media in _check_quarantine. Binding would hand it a detour
        # around that gate (bind, then let an export sign it), so it may bind
        # only what it can already read.
        md = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
        if not (_is_public_default_master(current_user) and md.get("private_media")):
            return "admin"
    if getattr(current_user, "_storage_on_behalf_of", False) and obj.owner_user_id == current_user.id:
        row = _presented_tenant_key(request, db)
        return f"service:{(row.label or row.tenant_id) if row else 'unknown'}"
    # project-uploader: its machine account manages the bindings of what it stored itself.
    row = _project_uploader_key(request, db)
    if _is_profile_account(current_user, row) and obj.owner_user_id == current_user.id:
        return f"profile:{row.label or row.tenant_id}"
    # Same answer for "not yours" and "not there": no existence oracle.
    raise HTTPException(status_code=404, detail="Not found")


def _check_project_grant_scope(request: Request, db: Session, scope: str) -> None:
    """project-uploader binds its own objects to agents and its own scopes only."""
    from storage import route_profiles
    row = _project_uploader_key(request, db)
    if row is not None and not route_profiles.project_scope_allowed(scope, _key_sign_scopes(row) or ()):
        raise HTTPException(status_code=403, detail={"error": "scope not allowed for this key", "code": "scope_not_allowed"})


def _check_post_signer_grant(request: Request, db: Session, obj, scope: str) -> None:
    """#7025 (review 34357 M1): a post-signer key binds and unbinds directly
    (POST/DELETE /storage/objects/{id}/grants) inside the same limits it signs
    and publishes in: a scope its sign_scopes cover (content-post:*) and an
    object of a tenant in its sign_tenants. Checked before anything changes."""
    from storage import route_profiles, scope_rules
    row = _presented_tenant_key(request, db)
    if row is None or getattr(row, "route_profile", None) != route_profiles.POST_SIGNER:
        return
    own = _key_sign_scopes(row)  # None = not narrowed, exactly as /storage/sign reads it
    if own is not None and not scope_rules.sign_scope_matches(scope, own):
        raise HTTPException(status_code=403, detail={"error": "scope not allowed for this key", "code": "scope_not_allowed"})
    tenants = {t.strip() for t in (row.sign_tenants or "").split(",") if t.strip()}
    if getattr(obj, "tenant_id", None) not in tenants:
        raise HTTPException(status_code=403, detail={"error": "object outside this key's tenant", "code": "tenant_not_allowed"})


def _grant_object(object_id: int, db: Session):
    obj = db.query(StorageObject).filter(StorageObject.id == object_id).first()
    if not obj or getattr(obj, "tombstoned_at", None) is not None:
        raise HTTPException(status_code=404, detail="Not found")
    return obj


def _validate_scope(scope: str) -> str:
    from storage import signing as _signing
    scope = (scope or "").strip()
    if not _signing.SCOPE_RE.match(scope):
        raise HTTPException(status_code=422, detail={"error": "scope must look like '<kind>:<id>'", "code": "invalid_scope"})
    return scope


@router.post("/objects/{object_id}/grants")
def create_media_grant(
    object_id: int,
    payload: GrantRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bind an object to a scope so POST /storage/sign may sign it there."""
    from models import MediaGrant
    scope = _validate_scope(payload.scope)
    obj = _grant_object(object_id, db)
    _check_post_signer_grant(request, db, obj, scope)  # #7025, before the owner check answers anything
    via = _require_grant_authority(obj, current_user, request, db)
    _check_project_grant_scope(request, db, scope)
    _refuse_reserved_scope(_presented_tenant_key(request, db), scope)
    existing = db.query(MediaGrant).filter(MediaGrant.object_id == obj.id, MediaGrant.scope == scope).first()
    if existing:
        return {"object_id": obj.id, "scope": scope, "created": False}
    db.add(MediaGrant(object_id=obj.id, scope=scope, granted_by_user_id=current_user.id, granted_via=via))
    db.commit()
    print(f"🔗 grant object={obj.id} scope={scope} by_user={current_user.id} via={via}", flush=True)
    if getattr(obj, "encrypted", False):
        from storage.encrypted_io import emit_event
        emit_event("encrypted_share", {"object_id": obj.id, "owner_user_id": obj.owner_user_id,
                                       "tenant_id": obj.tenant_id, "scope": scope, "by_user_id": current_user.id})
    return {"object_id": obj.id, "scope": scope, "created": True}


# --- Plaintext copy of an own encrypted image (6701/I32) -------------------
# Contract (post 6701, t-bd38409061c2): cloud-api's portal key (flag
# may_assert_mensch) sends X-On-Behalf-Of: <owner> and X-Mensch-Direkt: 1 only
# when the signed-in person herself asks in the portal. Her agents come through
# cloud-api with the same X-On-Behalf-Of, so the assurance is the only line
# between them; storage-api checks it, cloud-api guarantees it.
PLAIN_COPY_CONTEXT = "klartext-kopie:"


def _require_mensch_direkt(request: Request, db: Session, current_user) -> str:
    """The audit label of the assuring key, or 403 mensch_direkt_noetig."""
    row = _presented_tenant_key(request, db)
    if (row is None or not bool(getattr(row, "may_assert_mensch", False))
            or (request.headers.get("x-mensch-direkt") or "").strip() != "1"
            or not getattr(current_user, "_storage_on_behalf_of", False)):
        raise HTTPException(status_code=403, detail={
            "error": "only the owner herself, in the portal, may make a plaintext copy",
            "code": "mensch_direkt_noetig"})
    return f"mensch-direkt:{row.label or row.tenant_id}"


@router.post("/objects/{object_id}/klartext-kopie", status_code=201)
async def create_plain_copy(
    object_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Decrypt an own encrypted image into a new, private, unencrypted object
    of the same owner, for a post (media_bind). The original stays encrypted.
    A second call returns the existing copy (200, created=false)."""
    from storage import encrypted_io as _eio
    from storage.encryption import EncryptionError, decrypt_all, unwrap_dek
    via = _require_mensch_direkt(request, db, current_user)
    obj = _grant_object(object_id, db)
    if obj.owner_user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Not found")  # no existence oracle
    if not getattr(obj, "encrypted", False):
        raise HTTPException(status_code=409, detail={
            "error": "the object is not encrypted; bind it directly", "code": "nicht_verschluesselt"})
    if not (obj.mime_type or "").lower().startswith("image/"):
        raise HTTPException(status_code=415, detail={
            "error": "only images get a plaintext copy", "code": "nur_bilder"})
    context = f"{PLAIN_COPY_CONTEXT}{obj.id}"
    existing = (db.query(StorageObject)
                .filter(StorageObject.owner_user_id == current_user.id, StorageObject.context == context,
                        StorageObject.tombstoned_at.is_(None))
                .order_by(StorageObject.id).first())
    if existing is not None:
        response.status_code = 200
        return {"id": existing.id, "kopie_von": obj.id, "encrypted": False, "created": False}
    # #4870: the copy is decrypted and stored under the object's own tenant. An
    # object without one is not guessed onto the operator tenant: no copy.
    tenant = (obj.tenant_id or "").strip()
    if not tenant:
        raise HTTPException(status_code=409, detail={
            "error": "the object carries no tenant; no plaintext copy is made", "code": "mandant_unbekannt"})
    path = generic_storage.encrypted_path_for_key(obj.object_key, tenant)
    if not path.exists():
        raise HTTPException(status_code=404, detail={"error": "encrypted file missing", "code": "file_missing"})
    try:
        dek, rewrapped = await asyncio.to_thread(unwrap_dek, obj)  # KMS call off the event loop
        _eio.lazy_rewrap(db, obj, rewrapped)
        data = await asyncio.to_thread(decrypt_all, path, dek, object_key=obj.object_key, tenant=tenant)
        name = _eio.real_filename(obj, dek) or f"bild-{obj.id}"
    except EncryptionError as exc:
        raise _encryption_http_error(exc)
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else None)
    _eio.log_decrypt(db, obj, _eio.principal_of(current_user, False, None), "klartext-kopie", ip, None)
    copy = await save_file_and_record(db, owner_user_id=current_user.id, data=data, original_filename=name,
                                      context=context, is_public=False, tenant_id=tenant,
                                      mime_type=obj.mime_type)
    md = dict(copy.metadata_json) if isinstance(copy.metadata_json, dict) else {}
    md.update({"tenant_id": tenant, "private_media": True, "kopie_von": obj.id,
               "kopie_am": datetime.now(timezone.utc).isoformat(), "kopie_durch": via})
    copy.metadata_json = md
    copy.is_public = False
    db.commit()
    _eio.emit_event("encrypted_plain_copy", {"object_id": obj.id, "copy_id": copy.id,
                                             "owner_user_id": obj.owner_user_id, "tenant_id": tenant, "via": via})
    print(f"🔓 plain copy object={obj.id} copy={copy.id} owner={current_user.id} via={via}", flush=True)
    return {"id": copy.id, "kopie_von": obj.id, "encrypted": False, "created": True}


@router.get("/objects/{object_id}/grants")
def list_media_grants(
    object_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from models import MediaGrant
    obj = _grant_object(object_id, db)
    _require_grant_authority(obj, current_user, request, db)
    rows = db.query(MediaGrant).filter(MediaGrant.object_id == obj.id).order_by(MediaGrant.id).all()
    return {"object_id": obj.id, "grants": [
        {"scope": g.scope, "granted_by_user_id": g.granted_by_user_id, "granted_via": g.granted_via,
         "created_at": g.created_at.isoformat() if g.created_at else None} for g in rows]}


@router.delete("/objects/{object_id}/grants")
def delete_media_grant(
    object_id: int,
    request: Request,
    scope: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from models import MediaGrant
    scope = _validate_scope(scope)
    obj = _grant_object(object_id, db)
    _check_post_signer_grant(request, db, obj, scope)  # #7025, before the owner check answers anything
    via = _require_grant_authority(obj, current_user, request, db)
    _check_project_grant_scope(request, db, scope)
    _refuse_reserved_scope(_presented_tenant_key(request, db), scope)
    n = db.query(MediaGrant).filter(MediaGrant.object_id == obj.id, MediaGrant.scope == scope).delete()
    db.commit()
    print(f"🔗 ungrant object={obj.id} scope={scope} by_user={current_user.id} via={via} removed={n}", flush=True)
    return {"object_id": obj.id, "scope": scope, "deleted": bool(n)}


_FUER_AGENT_MAX = 100


def _sign_fuer_agent(payload: "SignRequest", scope: str) -> Optional[str]:
    """#7538: validated agent name for a delegated signing, or None.

    Only a person scope can be read on behalf of that person's agent; the
    name goes into the log, so it must be one printable line."""
    raw = payload.fuer_agent
    if raw is None:
        return None
    name = str(raw).strip()
    if not name or len(name) > _FUER_AGENT_MAX or not name.isprintable():
        raise HTTPException(status_code=422, detail={"error": f"fuer_agent: 1..{_FUER_AGENT_MAX} printable characters", "code": "invalid_fuer_agent"})
    if not scope.startswith("cloud-user:"):
        raise HTTPException(status_code=422, detail={"error": "fuer_agent needs a person scope cloud-user:<id>", "code": "fuer_agent_scope"})
    return name


def _delegated_meta(obj) -> dict:
    """#7538: what the caller needs to name and check the file it may now read.

    GET /storage/objects/{id} stays 404 for an agent the object is not bound
    to (#3030), so the delegated link carries these facts itself. Only for an
    object signed in the same step; names as in StorageObjectResponse."""
    return {k: getattr(obj, k, None) for k in (
        "original_filename", "mime_type", "file_size_bytes", "checksum", "width", "height")}


def _may_sign_encrypted(row, scope: str, granted_via: Optional[str]) -> bool:
    """#3230: a key flagged may_sign_encrypted (cloud-api) signs encrypted
    objects in any of its scopes. #5269: the chat-signer profile signs one
    only in a chat: scope and only when its own publish step bound it there,
    i.e. the owner shared it into that channel. Derived from the profile and
    the binding, so no column can widen it to other scopes."""
    from storage import route_profiles as _route_profiles
    from storage import scope_rules as _scope_rules

    if bool(getattr(row, "may_sign_encrypted", False)):
        return True
    return (getattr(row, "route_profile", None) == _route_profiles.CHAT_SIGNER
            and _scope_rules.scope_kind(scope) == "chat"
            and _scope_rules.is_publish_grant(row, scope, granted_via))


@router.post("/sign/sitzung-ende")
def end_link_session(
    payload: SitzungEndeRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """End a signer's session: its bound links stop opening at once (7038/I3).

    The portal's links live up to 15 minutes; this makes a logout immediate.
    Allowed for exactly the keys that may sign (sign_tenants), as the service's
    own act. Idempotent: `neu` is false when the session had ended before.
    """
    from storage import link_sitzung as _link_sitzung
    from storage import signing as _signing

    if request.headers.get("X-On-Behalf-Of"):
        raise HTTPException(status_code=400, detail={"error": "ending a session is the service's own act; drop X-On-Behalf-Of", "code": "on_behalf_not_allowed"})
    row = _presented_tenant_key(request, db)
    if not row or not any(t.strip() for t in (row.sign_tenants or "").split(",")):
        raise HTTPException(status_code=403, detail={"error": "only a signing key may end a link session", "code": "sign_not_allowed"})
    if not _signing.valid_sitzung(payload.sitzung):
        raise HTTPException(status_code=422, detail={"error": "sitzung: 16-64 characters A-Z a-z 0-9 _ -", "code": "invalid_sitzung"})
    neu = _link_sitzung.beenden(db, payload.sitzung, row.label or row.tenant_id)
    return {"sitzung_beendet": True, "neu": neu}


def _logout_antwort(status: int, body: dict):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=status, content=body, headers={"Cache-Control": "no-store"})


@router.post("/backchannel_logout")
def backchannel_logout(
    logout_token: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    """Back-Channel Logout receiver (OIDC Back-Channel Logout 1.0, Projekt 52).

    The auth-api posts a signed logout_token when a browser session ends; the
    link session derived from its sid ends here, so every link bound to that
    login answers 403 sitzung_beendet at once. No key: the token is the proof
    (storage/logout_token.py). 400 per the standard for a bad token, 503 when
    the issuer's keys cannot be read (the sender retries).
    """
    import logging
    from storage import link_sitzung as _link_sitzung
    from storage import logout_token as _logout_token

    pruefer = _logout_token.pruefer()
    if pruefer is None:
        return _logout_antwort(501, {"error": "backchannel logout is not set up on this instance",
                                     "code": "backchannel_nicht_eingerichtet"})
    try:
        sid = pruefer.sid(logout_token)
    except _logout_token.LogoutTokenUngueltig as exc:
        logging.getLogger("gunicorn.error").warning("backchannel_logout refused: %s", exc)
        return _logout_antwort(400, {"error": "invalid_request", "error_description": str(exc)})
    except _logout_token.AusstellerNichtErreichbar as exc:
        logging.getLogger("gunicorn.error").warning("backchannel_logout: issuer keys unavailable: %s", exc)
        return _logout_antwort(503, {"error": "temporarily_unavailable", "error_description": "issuer keys unavailable"})
    neu = _link_sitzung.beenden(db, _logout_token.sitzung_aus_sid(sid), "backchannel:" + pruefer.issuer)
    return _logout_antwort(200, {"sitzung_beendet": True, "neu": neu})


def _sign_public_media() -> bool:
    """#6561: sign public files too. Set on customer instances whose nginx lets
    /storage/media through only with sig= (written by the same customer-run
    template as that vhost rule); the core hands out the stable bare URL."""
    return os.getenv("STORAGE_SIGN_PUBLIC_MEDIA", "").strip() == "1"


@router.post("/sign")
def sign_media_links(
    payload: SignRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Mint short-lived read URLs for objects bound to a scope (Post 5235).

    Only an active service key whose sign_tenants lists `tenant` may call
    this. Public objects come back unsigned; non-public ones only with a
    grant for `scope`. Errors are per id, so one bad id never fails the
    export it belongs to.
    """
    from datetime import timezone
    from models import MediaGrant
    from storage import route_profiles as _route_profiles
    from storage import scope_rules as _scope_rules
    from storage import signing as _signing

    if request.headers.get("X-On-Behalf-Of"):
        raise HTTPException(status_code=400, detail={"error": "signing is the service's own act; drop X-On-Behalf-Of", "code": "on_behalf_not_allowed"})
    row = _presented_tenant_key(request, db)
    tenants = {t.strip() for t in ((row.sign_tenants if row else None) or "").split(",") if t.strip()}
    # sign_tenants alone authorises this (set only by the operator). It does
    # NOT require is_service: a pure signing key must not also be able to act
    # on behalf of arbitrary people via X-On-Behalf-Of.
    if not row or payload.tenant not in tenants:
        raise HTTPException(status_code=403, detail={"error": "this key may not sign for this tenant", "code": "sign_not_allowed"})
    scope = _validate_scope(payload.scope)
    _refuse_reserved_scope(row, scope)
    allowed = _key_sign_scopes(row)
    if allowed is not None and not _scope_rules.sign_scope_matches(scope, allowed):
        raise HTTPException(status_code=403, detail={"error": "this key may not sign this scope", "code": "scope_not_allowed"})
    if not (1 <= payload.ttl <= _signing.MAX_TTL_SECONDS):
        raise HTTPException(status_code=422, detail={"error": f"ttl must be 1..{_signing.MAX_TTL_SECONDS}", "code": "invalid_ttl"})
    if not (1 <= len(payload.ids) <= _signing.MAX_IDS_PER_REQUEST):
        raise HTTPException(status_code=422, detail={"error": f"1..{_signing.MAX_IDS_PER_REQUEST} ids", "code": "invalid_ids"})
    if not _signing.is_configured():
        raise HTTPException(status_code=503, detail={"error": "signing not configured", "code": "sign_unconfigured"})
    sitzung = payload.sitzung
    if sitzung is not None:
        from storage import link_sitzung as _link_sitzung
        if not _signing.valid_sitzung(sitzung):
            raise HTTPException(status_code=422, detail={"error": "sitzung: 16-64 characters A-Z a-z 0-9 _ -", "code": "invalid_sitzung"})
        if _link_sitzung.beendet(db, sitzung):
            # A late signing call must not reopen a session that just ended.
            raise HTTPException(status_code=403, detail={"error": "this session has ended", "code": "sitzung_beendet"})

    fuer_agent = _sign_fuer_agent(payload, scope)
    agent_mandant = str(payload.agent_mandant or "").strip() if fuer_agent is not None else None
    if fuer_agent is not None and not agent_mandant:
        raise HTTPException(status_code=422, detail={"error": "fuer_agent needs agent_mandant", "code": "agent_mandant_fehlt"})
    ids = list(dict.fromkeys(int(i) for i in payload.ids))
    # #3329: a key flagged may_sign_intern (cloud-api, which checked that the
    # reader is signed in to this tenant) signs intern objects without a grant.
    may_level = bool(getattr(row, "may_sign_intern", False))
    readers = None
    if may_level and payload.leser_mandanten is not None and fuer_agent is None:
        if len(payload.leser_mandanten) > 100:
            raise HTTPException(status_code=422, detail={"error": "at most 100 leser_mandanten", "code": "invalid_leser_mandanten"})
        readers = {str(t).strip() for t in payload.leser_mandanten if str(t).strip()}
    objs = {o.id: o for o in db.query(StorageObject).filter(StorageObject.id.in_(ids)).all()}
    grant_via = {g.object_id: g.granted_via for g in db.query(MediaGrant.object_id, MediaGrant.granted_via).filter(
        MediaGrant.scope == scope, MediaGrant.object_id.in_(ids)).all()}
    if fuer_agent is not None:
        # #7538: an agent reads what its person owns, not what others shared with her.
        grant_via = {k: v for k, v in grant_via.items() if v in BESITZ_VIA}
    granted = set(grant_via)
    # project-uploader signs only what its machine account stored itself, even
    # when someone else bound a foreign object to its scope. 6725/I2: except a
    # file its own publish step bound to a task (aufgabe:); never on
    # project-api:canvas, which is no publish kind.
    own_only = None
    if row.route_profile == _route_profiles.PROJECT_UPLOADER:
        own_only = current_user.id if _is_profile_account(current_user, row) else -1
    base_url = get_base_url_from_request(request).rstrip("/")
    now = time.time()
    items = []
    signed_n = 0
    min_ttl = payload.ttl  # #3235: expires_at must not promise more than the shortest link
    for oid in ids:
        o = objs.get(oid)
        if o is None or getattr(o, "tombstoned_at", None) is not None:
            items.append({"id": oid, "error": "not_found"}); continue
        if (own_only is not None and o.owner_user_id != own_only
                and not _scope_rules.is_publish_grant(row, scope, grant_via.get(oid))):
            items.append({"id": oid, "error": "not_granted"}); continue
        # #3329 (contract with Cloud-worker, variant B): `tenant` stays the
        # instance tenant for the key and the grant path. Without a grant a
        # level reads only for a verified reader: personal when the object's
        # tenant is one of leser_mandanten, intern when there is any.
        level = object_level(o) if readers is not None else None
        level_ok = (level == "personal" and o.tenant_id in readers) or (level == "intern" and bool(readers))
        # #4087 (Alex 26.11.): an upload of the reader's own tenant, by origin_tenant,
        # private_media included. Only from a may_sign_intern key (cloud-api checked
        # the reader's tenants), never the instance tenant itself (operator agents
        # keep the per-grant rule), never encrypted.
        _origin = getattr(o, "origin_tenant", None)
        tenant_ok = bool(readers is not None and _origin and _origin in readers
                         and _origin != payload.tenant and not getattr(o, "encrypted", False))
        if o.tenant_id != payload.tenant and not level_ok:
            items.append({"id": oid, "error": "wrong_tenant"}); continue
        if getattr(o, "abuse_status", None) == "hit":  # #3329 (c)
            items.append({"id": oid, "error": "abuse_blocked"}); continue
        md = o.metadata_json if isinstance(o.metadata_json, dict) else {}
        url = f"{base_url}/storage/media/{oid}"
        public = bool(o.is_public and not md.get("private_media"))
        if public and not _sign_public_media():
            items.append({"id": oid, "url": url, "signed": False, "public": True}); continue
        if not public and oid not in granted and not level_ok and not tenant_ok:
            items.append({"id": oid, "error": "not_granted"}); continue
        if not public and fuer_agent is not None and (_origin or o.tenant_id) != agent_mandant:
            # #7538: an agent in another tenant does not read its person's files here.
            items.append({"id": oid, "error": "not_granted"}); continue
        # #3230: only a key flagged may_sign_encrypted (cloud-api) mints links
        # for encrypted objects; the other signing keys of the tenant could
        # otherwise sign any agent's scope and read its encrypted files.
        if getattr(o, "encrypted", False) and (fuer_agent is not None
                                               or not _may_sign_encrypted(row, scope, grant_via.get(oid))):
            items.append({"id": oid, "error": "encrypted_sign_not_allowed"}); continue
        # #3230: an encrypted object's link lives at most 5 minutes.
        _ttl = min(payload.ttl, 300) if getattr(o, "encrypted", False) else payload.ttl
        min_ttl = min(min_ttl, _ttl)
        if (level_ok or public) and _ttl >= 120:
            # #3329: personal/intern images are embedded over and over. Signing from the
            # start of the current minute gives the same URL for 60 s, so the
            # browser cache holds; the link still lives at least ttl-60 s.
            s = _signing.sign(oid, _ttl, now=int(now) // 60 * 60, sitzung=sitzung)
            min_ttl = min(min_ttl, int(s["exp"]) - int(now))
        else:
            s = _signing.sign(oid, _ttl, now=now, sitzung=sitzung)
        _item = {"id": oid, "url": f"{url}?{_signing.link_query(s)}", "signed": True}
        if public:
            _item["public"] = True  # #6561: signed only because this instance's web server wants sig=
        if level_ok:
            _item["visibility_level"] = level
            _item["tenant"] = o.tenant_id  # cloud-api checks personal against it too
        elif tenant_ok and oid not in granted:
            _item["origin_tenant"] = _origin  # #4087: read as a member of this tenant
        if getattr(o, "encrypted", False):
            # Always marked: the portal (#3235) recognises encrypted files by
            # this flag, also when the requested ttl needed no capping.
            _item["encrypted"] = True
            try:
                from storage import encrypted_io as _eio
                _eio.log_sign(db, o, row.label or row.tenant_id, scope, _ttl)
            except Exception as _exc:  # the audit row must never cost the link
                print(f"⚠️ encrypted sign log failed object={oid}: {type(_exc).__name__}", flush=True)
        if _ttl != payload.ttl:
            _item["ttl"] = _ttl
        if fuer_agent is not None and not public:
            _item["fuer_agent"] = True
            _item["meta"] = _delegated_meta(o)
            print(f"✍️ sign-delegiert key={row.label or row.tenant_id} agent={fuer_agent!r} mandant={agent_mandant!r} scope={scope} id={oid} ttl={_ttl}", flush=True)
        items.append(_item)
        signed_n += 1
    expires = datetime.fromtimestamp(int(now) + min_ttl, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    print(f"✍️ sign key={row.label or row.tenant_id} tenant={payload.tenant} scope={scope} ids={len(ids)} signed={signed_n} ttl={payload.ttl}", flush=True)
    return {"expires_at": expires, "items": items}


def _reject_scope_for_foreign_owner(scope: Optional[str], owner_email: Optional[str], current_user) -> None:
    """grant_scope binds only what the caller owns; owner_email hands the
    object to someone else. Together they would store the file and silently
    skip the binding (api-ai, 2026-10-11) — refuse before anything is stored."""
    if not scope or not owner_email:
        return
    if owner_email.strip().lower() != (getattr(current_user, "email", None) or "").strip().lower():
        raise HTTPException(status_code=422, detail={
            "error": "grant_scope cannot be combined with owner_email for another owner",
            "code": "grant_scope_owner_mismatch"})


_MAX_UPLOAD_SCOPES = 20


def _check_upload_scope(scope: Optional[str]) -> Optional[str]:
    """Validate grant_scope BEFORE anything is stored (422 leaves no object).

    One scope or a comma-separated list (one attachment for several agents,
    Post 5411). Returned normalised: de-duplicated, order kept, joined by ",".
    """
    if scope is None or not str(scope).strip():
        return None
    scopes = list(dict.fromkeys(_validate_scope(part) for part in str(scope).split(",") if part.strip()))
    if not scopes:
        return None
    # 6689/I2: a reserved kind (chat:) is bound only through the publish step
    # of its own key, never as a side effect of an upload.
    from storage import scope_rules
    if any(scope_rules.is_reserved(s) for s in scopes):
        raise HTTPException(status_code=403, detail={"error": "this scope kind is bound only through /grants/share", "code": "scope_reserved"})
    # 6924/I5: a post gets a file only through the publish step (#3319), never
    # as a side effect of an upload; no upload has ever bound one (03.12.).
    if any(s.startswith("content-post:") for s in scopes):
        raise HTTPException(status_code=403, detail={"error": "a post is bound only through /grants/share", "code": "scope_reserved"})
    if len(scopes) > _MAX_UPLOAD_SCOPES:
        raise HTTPException(status_code=422, detail={"error": f"at most {_MAX_UPLOAD_SCOPES} scopes", "code": "too_many_scopes"})
    return ",".join(scopes)


def _check_person_scopes(request: Request, db: Session, current_user, scope: Optional[str]) -> None:
    """6924/I5: binding a file into a person's scope (cloud-user:<n>) at upload.

    Only the person themself (also through X-On-Behalf-Of), the portal of the
    cloud-api (may_assert_origin), the gateway (may_assert_scope) or the
    master key may do it. Any other key would drop files into a stranger's
    list. Refused before anything is stored. Reading is not affected.
    """
    persons = [s for s in (scope or "").split(",") if s.startswith("cloud-user:")]
    if not persons:
        return
    own = f"cloud-user:{getattr(current_user, 'id', None)}"
    if all(s == own for s in persons):
        return
    key = (request.headers.get("X-API-KEY") or "").strip()
    from storage.origin_tenant import _is_master
    if key and _is_master(key):
        return
    from models import TenantAPIKey
    row = (db.query(TenantAPIKey.may_assert_origin, TenantAPIKey.may_assert_scope)
           .filter(TenantAPIKey.api_key == key, TenantAPIKey.is_active.is_(True)).first()) if key else None
    if row is not None and (row[0] or row[1]):
        return
    raise HTTPException(status_code=403, detail={
        "error": "this key may not bind a file to another person", "code": "scope_not_allowed"})


def _upload_scopes(request: Request, db: Session, current_user, scope: Optional[str]) -> Optional[str]:
    """grant_scope of an upload path: validated, checked for foreign persons
    (6924/I5), plus the person behind the gateway (#4969)."""
    checked = _check_upload_scope(scope)
    _check_person_scopes(request, db, current_user, checked)
    return _mit_person(db, checked)


def _mit_person(db: Session, scope: Optional[str]) -> Optional[str]:
    """#4969: add the scope of the person behind the gateway (X-Caller-Person).

    The person comes first, so a list at the limit still binds them; the
    caller's own scopes follow. Without a trusted, known person: unchanged.
    """
    from storage import caller_person
    person = caller_person.scope(db)
    if not person:
        return scope
    scopes = list(dict.fromkeys([person, *[s for s in (scope or "").split(",") if s]]))
    if len(scopes) > _MAX_UPLOAD_SCOPES:
        raise HTTPException(status_code=422, detail={"error": f"at most {_MAX_UPLOAD_SCOPES} scopes", "code": "too_many_scopes"})
    return ",".join(scopes)


def _bind_on_upload(db: Session, obj, scope: Optional[str], current_user) -> Optional[str]:
    """Bind a just-stored object to `scope` (Post 5250, variant c).

    Safe without owner/admin checks: the caller supplied these bytes in this
    very request, so the binding cannot unlock anything that was not already
    theirs. Only a filename-dedupe replay returns an existing row, and that
    row belongs to the same owner by construction — checked anyway.

    `scope` is what _check_upload_scope returned: one scope or several joined
    by ",". All of them are bound in one commit, so an object is never bound
    to only part of the list.

    Returns the scope(s) bound afterwards in the same form, or None. Callers
    put it into the response (`grant_scope`) so a client can tell "bound"
    from "sent".
    """
    if not scope or obj is None:
        return None
    from models import MediaGrant
    if getattr(obj, "owner_user_id", None) != getattr(current_user, "id", None):
        print(f"🔗 upload grant skipped object={obj.id}: owner mismatch", flush=True)
        return None
    scopes = [s for s in scope.split(",") if s]
    have = {g.scope for g in db.query(MediaGrant.scope).filter(
        MediaGrant.object_id == obj.id, MediaGrant.scope.in_(scopes)).all()}
    new = [s for s in scopes if s not in have]
    if new:
        for s in new:
            db.add(MediaGrant(object_id=obj.id, scope=s, granted_by_user_id=current_user.id, granted_via="upload"))
        db.commit()
        print(f"🔗 upload grant object={obj.id} scope={','.join(new)} by_user={current_user.id}", flush=True)
    return ",".join(scopes)


class GrantMoveRequest(BaseModel):
    tenant: str
    from_scope: str
    to_scope: str


def _scope_family(scope: str) -> str:
    """'cloud-session:x' and 'cloud-session-x:ab' -> 'cloud'. Moves stay inside one family."""
    return scope.split(":", 1)[0].split("-", 1)[0]


@router.post("/grants/move")
def move_media_grants(
    payload: GrantMoveRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Re-point every binding of one scope to another (Post 5250: agent rename).

    Same gate as POST /storage/sign: an active service key whose sign_tenants
    lists `tenant`, no X-On-Behalf-Of. It grants nothing new — that key may
    already sign any scope of its tenant — and it only touches objects of
    that tenant. Moves stay inside one scope family ("cloud-…"), so a
    rename can never re-label a post's images as an agent's.
    If the object already carries `to_scope`, the old row is dropped (merge).
    """
    from models import MediaGrant

    if request.headers.get("X-On-Behalf-Of"):
        raise HTTPException(status_code=400, detail={"error": "moving grants is the service's own act; drop X-On-Behalf-Of", "code": "on_behalf_not_allowed"})
    row = _presented_tenant_key(request, db)
    tenants = {t.strip() for t in ((row.sign_tenants if row else None) or "").split(",") if t.strip()}
    # sign_tenants alone authorises this (set only by the operator). It does
    # NOT require is_service: a pure signing key must not also be able to act
    # on behalf of arbitrary people via X-On-Behalf-Of.
    if not row or payload.tenant not in tenants:
        raise HTTPException(status_code=403, detail={"error": "this key may not manage grants for this tenant", "code": "sign_not_allowed"})
    _refuse_scoped_key_for_grant_management(row)
    src = _validate_scope(payload.from_scope)
    dst = _validate_scope(payload.to_scope)
    from storage import scope_rules
    if scope_rules.is_reserved(src) or scope_rules.is_reserved(dst):
        # A channel or task id never changes; nobody re-labels its bindings.
        raise HTTPException(status_code=403, detail={"error": "bindings of a reserved scope kind are not moved", "code": "scope_reserved"})
    if src == dst:
        raise HTTPException(status_code=422, detail={"error": "from_scope equals to_scope", "code": "same_scope"})
    if _scope_family(src) != _scope_family(dst):
        raise HTTPException(status_code=422, detail={"error": "scopes must belong to the same family", "code": "cross_family"})

    rows = (
        db.query(MediaGrant)
        .join(StorageObject, StorageObject.id == MediaGrant.object_id)
        .filter(MediaGrant.scope == src, StorageObject.tenant_id == payload.tenant)
        .all()
    )
    have_dst = {g.object_id for g in db.query(MediaGrant.object_id).filter(
        MediaGrant.scope == dst, MediaGrant.object_id.in_([r.object_id for r in rows] or [-1])).all()}
    moved = merged = 0
    for g in rows:
        if g.object_id in have_dst:
            db.delete(g); merged += 1
        else:
            g.scope = dst; moved += 1
    # Shares made by `src` name it as sender; follow the rename so the
    # sender can still see and revoke them under its new scope.
    for g in (
        db.query(MediaGrant)
        .join(StorageObject, StorageObject.id == MediaGrant.object_id)
        .filter(MediaGrant.granted_via.in_([_SHARE_VIA + src, _SHARE_RO_VIA + src]),
                StorageObject.tenant_id == payload.tenant)
        .all()
    ):
        g.granted_via = g.granted_via[: g.granted_via.index(":") + 1] + dst
    # #3329: an agent's share links follow the rename, else they would die
    # with the old scope's binding.
    try:
        from models import ShareLink
        moved_ids = [r.object_id for r in rows]
        if moved_ids:
            db.query(ShareLink).filter(ShareLink.created_by == "agent:" + src,
                                       ShareLink.object_id.in_(moved_ids)).update(
                {ShareLink.created_by: "agent:" + dst}, synchronize_session=False)
    except Exception as e:
        print(f"⚠️ grants move: share links not renamed: {e}", flush=True)
    db.commit()
    print(f"🔗 grants move key={row.label or row.tenant_id} tenant={payload.tenant} {src} -> {dst} moved={moved} merged={merged}", flush=True)
    return {"from_scope": src, "to_scope": dst, "moved": moved, "merged": merged}


_SHARE_MAX_TARGETS = 19  # 20 scopes per object at upload; one is the sharer's own


# granted_via of a share; the sender's scope follows. share-ro: is the same,
# but the recipient may not pass it on. One source with the gate (7128/I4).
_SHARE_VIA, _SHARE_RO_VIA = _grant_restrict.SHARE_PREFIXES


def _shared_by(via: Optional[str]) -> Optional[str]:
    for p in (_SHARE_VIA, _SHARE_RO_VIA):
        if via and via.startswith(p):
            return via[len(p):] or None
    return None


class GrantShareRequest(BaseModel):
    tenant: str
    object_id: int
    # One of the three. from_person (publish step only, 6689/I2): the person's
    # canonical e-mail as the caller verified it; storage-api turns it into
    # that person's scope cloud-user:<storage user id>.
    from_scope: Optional[str] = None
    from_person: Optional[str] = None
    # Instead of from_scope for an agent of a private account (#6956): its scope,
    # for a post only, and only a video from "Webseiten-Medien". A field of its
    # own, so a storage-api that does not know it finds no source and refuses.
    from_private_agent: Optional[str] = None
    to_scopes: List[str]
    # False: the recipients may read but not pass the object on (cloud-api
    # sets this for recipients outside the sender's tenant, Post 5721).
    reshare: bool = True


def _share_grants(db: Session, obj, src: str, dsts: List[str], user_id, reshare: bool = True) -> List[str]:
    """Bind `dsts` to `obj` next to `src`; returns the scopes newly bound.

    Raises 403 not_granted unless `src` is already bound: only someone who
    may read the object can pass it on. Existing bindings stay untouched.
    """
    from models import MediaGrant

    have = {g.scope: g.granted_via for g in db.query(MediaGrant.scope, MediaGrant.granted_via).filter(MediaGrant.object_id == obj.id).all()}
    if src not in have:
        raise HTTPException(status_code=403, detail={"error": "from_scope is not bound to this object", "code": "not_granted"})
    if (have[src] or "").startswith(_SHARE_RO_VIA):
        raise HTTPException(status_code=403, detail={"error": "this object was shared with from_scope read-only; it may not be passed on", "code": "reshare_not_allowed"})
    via = (_SHARE_VIA if reshare else _SHARE_RO_VIA) + src
    new = [d for d in dsts if d not in have]
    for d in new:
        db.add(MediaGrant(object_id=obj.id, scope=d, granted_by_user_id=user_id, granted_via=via))
    if new:
        db.commit()
    return new


def _check_publish(db: Session, obj, src: str, dst: str) -> None:
    """The publish step (#3319, generalised in 6689/I2) takes only the
    source's own file, never one it merely received.

    An encrypted file goes only to a chat channel, and only a person's own
    upload (#5269, Alex 06.12.2026: sharing in a channel is the release for
    its members). chat: is reserved for the chat-signer profile, which then
    signs it there (_may_sign_encrypted). Everything else stays refused."""
    from models import MediaGrant
    from storage import scope_rules

    g = db.query(MediaGrant.granted_via).filter(MediaGrant.object_id == obj.id, MediaGrant.scope == src).first()
    if getattr(obj, "encrypted", False) and not (
            scope_rules.scope_kind(dst) == "chat" and src.startswith("cloud-user:")
            and g is not None and g[0] == "upload"):
        raise HTTPException(status_code=403, detail={"error": "encrypted objects go only to a chat, and only as a person's own upload", "code": "encrypted_publish_not_allowed"})
    if g is None:
        raise HTTPException(status_code=403, detail={"error": "from_scope is not bound to this object", "code": "not_granted"})
    if (g[0] or "").startswith((_SHARE_VIA, _SHARE_RO_VIA)):
        raise HTTPException(status_code=403, detail={"error": "only the source's own files may be published, not files shared with it", "code": "not_own_file"})


@router.post("/grants/share")
def share_media_grants(
    payload: GrantShareRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Let a scope that may read an object pass it on to other scopes (Post 5721).

    Same gate as /grants/move: an active key whose sign_tenants lists
    `tenant`, no X-On-Behalf-Of. The caller (cloud-api) has verified that
    the agent behind `from_scope` asked for this and that every target is
    an active agent of the same tenant. It only adds bindings, and only
    when `from_scope` is already bound, so it grants less than /move can.

    One cross-family step exists, the publish step (#3319, 6689/I2): a
    person's or an agent's own file goes to exactly one target whose kind
    the key lists in publish_families (content-post, chat). The caller has
    checked the source's identity and its right on the target. It is always
    read-only. A key narrowed by sign_scopes may use the publish step only,
    and only into its own scopes.

    An agent of a private account comes as `from_private_agent` (#6956): who it
    is, the caller knows; what the object is, only storage-api.
    """
    from storage import scope_rules

    if request.headers.get("X-On-Behalf-Of"):
        raise HTTPException(status_code=400, detail={"error": "sharing grants is the service's own act; drop X-On-Behalf-Of", "code": "on_behalf_not_allowed"})
    row = _presented_tenant_key(request, db)
    tenants = {t.strip() for t in ((row.sign_tenants if row else None) or "").split(",") if t.strip()}
    if not row or payload.tenant not in tenants:
        raise HTTPException(status_code=403, detail={"error": "this key may not manage grants for this tenant", "code": "sign_not_allowed"})
    if sum(s is not None for s in (payload.from_scope, payload.from_person, payload.from_private_agent)) != 1:
        raise HTTPException(status_code=422, detail={"error": "give exactly one of from_scope, from_person and from_private_agent", "code": "invalid_source"})
    dsts = list(dict.fromkeys(_validate_scope(d) for d in payload.to_scopes))
    if not (1 <= len(dsts) <= _SHARE_MAX_TARGETS):
        raise HTTPException(status_code=422, detail={"error": f"1..{_SHARE_MAX_TARGETS} to_scopes", "code": "invalid_targets"})
    if payload.from_person is not None:
        src = _person_scope(db, payload.from_person)
        if not scope_rules.is_publish(row, src, dsts):
            raise HTTPException(status_code=422, detail={"error": "from_person is only for the publish step", "code": "invalid_source"})
    elif payload.from_private_agent is not None:
        src = _validate_scope(payload.from_private_agent)
        if not scope_rules.is_publish(row, src, dsts) or scope_rules.scope_kind(dsts[0]) != "content-post":
            raise HTTPException(status_code=422, detail={"error": "from_private_agent is only for publishing to one content-post", "code": "invalid_source"})
    else:
        src = _validate_scope(payload.from_scope)
    publish = scope_rules.is_publish(row, src, dsts)
    if publish:
        _refuse_scope_outside_key(row, dsts[0])
        _refuse_reserved_scope(row, dsts[0])
    else:
        _refuse_scoped_key_for_grant_management(row)
        if any(scope_rules.is_reserved(d) for d in [src, *dsts]):
            # Inside a reserved kind only the publish step binds; a channel
            # never passes a file on to another channel.
            raise HTTPException(status_code=403, detail={"error": "a reserved scope kind is bound only through the publish step", "code": "scope_reserved"})
        if any(_scope_family(d) != _scope_family(src) for d in dsts):
            if len(dsts) == 1 and scope_rules.publish_source_ok(src, dsts[0]):
                raise HTTPException(status_code=403, detail={"error": f"this key may not publish to {scope_rules.scope_kind(dsts[0])!r}", "code": "publish_not_allowed"})
            raise HTTPException(status_code=422, detail={"error": "scopes must belong to the same family", "code": "cross_family"})
    obj = db.query(StorageObject).filter(StorageObject.id == payload.object_id).first()
    if obj is None or getattr(obj, "tombstoned_at", None) is not None or obj.tenant_id != payload.tenant:
        raise HTTPException(status_code=404, detail={"error": "object not found", "code": "not_found"})
    reshare = payload.reshare
    if payload.from_private_agent is not None and not _webseiten_medien.zugelassen(obj):
        raise HTTPException(status_code=403, detail={"error": "an agent of a private account shows only a video from its area Webseiten-Medien in a post", "code": "privat_konto"})
    if publish:
        _check_publish(db, obj, src, dsts[0])
        reshare = False  # a post or a channel never passes the file on
    new = _share_grants(db, obj, src, [d for d in dsts if d != src], current_user.id, reshare)
    if publish and new and getattr(obj, "encrypted", False):
        from storage.encrypted_io import emit_event
        for d in new:
            emit_event("encrypted_share", {"object_id": obj.id, "owner_user_id": obj.owner_user_id,
                                           "tenant_id": obj.tenant_id, "scope": d, "by_user_id": current_user.id})
    print(f"🔗 grants share key={row.label or row.tenant_id} object={obj.id} {src} -> {','.join(new) or '-'} reshare={reshare}{' publish' if publish else ''}", flush=True)
    out = {"object_id": obj.id, "from_scope": src, "shared": new,
           "already": [d for d in dsts if d not in new]}
    if publish:
        # The target shows the attachment; the publishing key may sign it there.
        out["file"] = {"filename": obj.original_filename, "mime_type": obj.mime_type,
                       "size_bytes": obj.file_size_bytes}
    return out


def _person_scope(db: Session, email: str) -> str:
    """cloud-user:<id> of the storage principal with exactly this e-mail.

    Principals are stored lower-case (/principals/ensure). Unknown address:
    the same 403 as an unbound source, so this is no address oracle."""
    addr = (email or "").strip().lower()
    user = db.query(User).filter(User.email == addr).first() if addr and "@" in addr else None
    if user is None:
        raise HTTPException(status_code=403, detail={"error": "from_scope is not bound to this object", "code": "not_granted"})
    return f"cloud-user:{int(user.id)}"


def _grant_gate(request: Request, db: Session, tenant: str, allow_scoped: bool = False):
    """Gate of the grant routes: key with `tenant` in sign_tenants, no X-On-Behalf-Of.

    allow_scoped: a key narrowed by sign_scopes passes too; the route must then
    keep it inside its own scopes (_refuse_scope_outside_key)."""
    if request.headers.get("X-On-Behalf-Of"):
        raise HTTPException(status_code=400, detail={"error": "managing grants is the service's own act; drop X-On-Behalf-Of", "code": "on_behalf_not_allowed"})
    row = _presented_tenant_key(request, db)
    tenants = {t.strip() for t in ((row.sign_tenants if row else None) or "").split(",") if t.strip()}
    if not row or tenant not in tenants:
        raise HTTPException(status_code=403, detail={"error": "this key may not manage grants for this tenant", "code": "sign_not_allowed"})
    if not allow_scoped:
        _refuse_scoped_key_for_grant_management(row)
    return row


class GrantUnshareRequest(BaseModel):
    tenant: str
    object_id: int
    from_scope: str
    scopes: List[str]


@router.post("/grants/unshare")
def unshare_media_grants(
    payload: GrantUnshareRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Revoke shares that `from_scope` made (Post 5721).

    Only bindings whose sender is `from_scope` are removed; a binding from
    an upload or from another sender stays. What a revoked recipient passed
    on is revoked with it, so a revoke reaches every copy of the share.
    """
    from models import MediaGrant

    row = _grant_gate(request, db, payload.tenant, allow_scoped=True)
    src = _validate_scope(payload.from_scope)
    targets = list(dict.fromkeys(_validate_scope(d) for d in payload.scopes))
    if not (1 <= len(targets) <= _SHARE_MAX_TARGETS):
        raise HTTPException(status_code=422, detail={"error": f"1..{_SHARE_MAX_TARGETS} scopes", "code": "invalid_targets"})
    # 6689/I2: a narrowed key (chat-signer) unbinds only inside its own scopes,
    # e.g. one attachment of a deleted message.
    _refuse_scope_outside_key(row, *targets)
    _refuse_reserved_scope(row, src, *targets)
    obj = db.query(StorageObject).filter(StorageObject.id == payload.object_id).first()
    if obj is None or getattr(obj, "tombstoned_at", None) is not None or obj.tenant_id != payload.tenant:
        raise HTTPException(status_code=404, detail={"error": "object not found", "code": "not_found"})

    grants = db.query(MediaGrant).filter(MediaGrant.object_id == obj.id).all()
    mine = [g for g in grants if g.scope in targets and _shared_by(g.granted_via) == src]
    revoked = [g.scope for g in mine]
    gone = set(revoked)
    cascade: List[str] = []
    todo = list(revoked)
    while todo:
        s = todo.pop()
        for g in grants:
            if g.scope not in gone and _shared_by(g.granted_via) == s:
                gone.add(g.scope); cascade.append(g.scope); todo.append(g.scope)
    for g in grants:
        if g.scope in gone:
            db.delete(g)
    if gone:
        db.commit()
    print(f"🔗 grants unshare key={row.label or row.tenant_id} object={obj.id} {src} -x {','.join(revoked) or '-'} cascade={','.join(cascade) or '-'}", flush=True)
    return {"object_id": obj.id, "from_scope": src, "revoked": revoked, "cascade": cascade,
            "not_shared_by_you": [t for t in targets if t not in revoked]}


class GrantLookupRequest(BaseModel):
    tenant: str
    scope: str
    object_ids: List[int]


@router.post("/grants/lookup")
def lookup_media_grants(
    payload: GrantLookupRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """How `scope` came to each object: who shared it and whether it may be passed on.

    Same gate as /grants/share. Lists only objects of `tenant` that carry
    `scope`; for others nothing comes back (no existence oracle beyond what
    the key may already sign). Also lists who `scope` shared each object
    with, so a sender sees what it can revoke.
    """
    from models import MediaGrant

    row = _grant_gate(request, db, payload.tenant)
    scope = _validate_scope(payload.scope)
    _refuse_reserved_scope(row, scope)
    ids = list(dict.fromkeys(int(i) for i in payload.object_ids))
    if not (1 <= len(ids) <= 200):
        raise HTTPException(status_code=422, detail={"error": "1..200 object_ids", "code": "invalid_ids"})
    rows = (
        db.query(MediaGrant)
        .join(StorageObject, StorageObject.id == MediaGrant.object_id)
        .filter(MediaGrant.object_id.in_(ids), StorageObject.tenant_id == payload.tenant,
                StorageObject.tombstoned_at.is_(None))
        .all()
    )
    own = {g.object_id: g for g in rows if g.scope == scope}
    items = []
    for oid in ids:
        g = own.get(oid)
        if g is None:
            continue
        items.append({
            "object_id": oid,
            "shared_by": _shared_by(g.granted_via),
            "reshare": not (g.granted_via or "").startswith(_SHARE_RO_VIA),
            "bound_at": g.created_at.isoformat() if g.created_at else None,
            "shared_with": sorted(x.scope for x in rows if x.object_id == oid and _shared_by(x.granted_via) == scope),
        })
    return {"scope": scope, "items": items}


class GrantDropRequest(BaseModel):
    tenant: str
    scope: str


@router.post("/grants/drop")
def drop_media_grants(
    payload: GrantDropRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove every binding of one scope at once (6689/I2: a deleted channel).

    Same gate as /grants/move: a key whose sign_tenants lists `tenant`, no
    X-On-Behalf-Of. A narrowed key (chat-signer) drops only inside its own
    scopes; a reserved kind only its own key. Touches objects of `tenant`
    only. The files stay with their owners; only this scope loses them.
    Exactly this scope: what other scopes shared onward stays.
    """
    from models import MediaGrant

    row = _grant_gate(request, db, payload.tenant, allow_scoped=True)
    scope = _validate_scope(payload.scope)
    _refuse_scope_outside_key(row, scope)
    _refuse_reserved_scope(row, scope)
    tenant_objects = db.query(StorageObject.id).filter(StorageObject.tenant_id == payload.tenant)
    n = (db.query(MediaGrant)
         .filter(MediaGrant.scope == scope, MediaGrant.object_id.in_(tenant_objects.scalar_subquery()))
         .delete(synchronize_session=False))
    db.commit()
    print(f"🔗 grants drop key={row.label or row.tenant_id} tenant={payload.tenant} scope={scope} dropped={n}", flush=True)
    return {"scope": scope, "dropped": n}


# 7128/I4 (G9): the only routes that verify a signature themselves; the gate
# above lets a request with ?sig= past only on these (GET/HEAD).
_SIGNED_MEDIA_ENDPOINTS = frozenset({get_media_variant, head_media_variant})
