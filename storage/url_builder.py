"""
Dynamic URL builder for storage objects.

URLs are built dynamically based on the current request context,
not stored in the database. This allows for:
- Easy domain/server changes
- Development vs production flexibility
- No database migrations when URLs change
"""

import ipaddress
import os
import re
import unicodedata
from typing import Optional
from urllib.parse import quote, urlsplit

from fastapi import Request

_TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})


def _share_name(original_filename: Optional[str]) -> str:
    """Readable, URL-safe file name for a share link ("" if nothing usable)."""
    base = (original_filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = base.translate(_TRANSLIT)
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name)
    name = re.sub(r"-{2,}", "-", name)
    name = re.sub(r"-?\.-?", ".", name).strip("-.")
    if "." not in name and "." in base:
        return ""  # nothing readable left of the stem (e.g. non-Latin name)
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = f"{stem[:120 - len(ext) - 1]}.{ext}" if dot and len(ext) <= 8 else name[:120]
    return name


def share_name(original_filename: Optional[str], checksum: Optional[str] = None) -> str:
    """The name in a share link: the readable file name, or (#7368) when none
    is left, the first 12 characters of the checksum plus the extension, so
    the link cannot be guessed from the id. "" when neither exists."""
    name = _share_name(original_filename)
    if name:
        return name
    cs = re.sub(r"[^A-Za-z0-9]", "", checksum or "")[:12]
    if len(cs) < 12:
        return ""
    base = (original_filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    ext = base.rpartition(".")[2] if "." in base else ""
    return f"{cs}.{ext}" if re.fullmatch(r"[A-Za-z0-9]{1,8}", ext) else cs


def build_share_url(object_id: int, original_filename: Optional[str], is_public: bool,
                    checksum: Optional[str] = None) -> Optional[str]:
    """Link meant to be handed to people outside: <share host>/<id>/<name>.

    Only for public objects — the share host changes the address, not the
    rights, so a private object would just answer 403 there. Off unless
    a share host is configured (storage.freigabe_adresse, #4754, else
    STORAGE_SHARE_BASE_URL): the host exists per instance, and a
    hard-coded default would hand out links into another instance's DB.
    #7368: the share host serves only <id>/<name>, never the bare id, so
    without any share name there is no share link.
    """
    from storage.config_fakten import freigabe_adresse
    base = freigabe_adresse()  # #4754: Config-API, sonst STORAGE_SHARE_BASE_URL
    if not base or not is_public:
        return None
    name = share_name(original_filename, checksum)
    return f"{base}/{int(object_id)}/{quote(name)}" if name else None


def build_storage_urls(
    object_id: int,
    tenant_id: str,
    checksum: Optional[str] = None,
    metadata_json: Optional[dict] = None,
    base_url: Optional[str] = None,
    storage_mode: str = "copy",
    stored_file_url: Optional[str] = None,
    mime_type: Optional[str] = None,
) -> dict:
    """
    Build URLs dynamically for a storage object.

    Args:
        object_id: Storage object ID
        tenant_id: Tenant ID
        checksum: File checksum for cache busting
        metadata_json: Metadata containing thumbnail_filename, webview_filename, etc.
        base_url: Base URL of the API (e.g., "https://api-storage.arkturian.com")
        storage_mode: Storage mode (copy, reference, external)
        stored_file_url: For external mode, use the stored proxy URL
        mime_type: MIME type of the file (e.g., "video/mp4") - used to add format=jpg for videos

    Returns:
        Dict with file_url, thumbnail_url, webview_url
    """
    if not base_url:
        # Fallback to default
        base_url = "https://api-storage.arkturian.com"

    base_url = base_url.rstrip("/")

    # For external mode, use the stored proxy URL if available
    if storage_mode == "external" and stored_file_url:
        file_url = stored_file_url
    else:
        # Main file URL uses the /storage/media/{id} endpoint
        file_url = f"{base_url}/storage/media/{object_id}"
        if checksum:
            file_url = f"{file_url}?v={checksum}"

    # Thumbnail URL - ALWAYS generated on-demand via media endpoint
    # No longer checking for metadata_json.thumbnail_filename - all variants are dynamic
    # For videos, add format=jpg to extract a frame instead of returning the video
    is_video = mime_type and mime_type.lower().startswith("video/")
    thumbnail_url = f"{base_url}/storage/media/{object_id}?variant=thumbnail"
    if is_video:
        thumbnail_url = f"{thumbnail_url}&format=jpg"
    if checksum:
        thumbnail_url = f"{thumbnail_url}&v={checksum}"

    # Webview URL - ALWAYS generated on-demand via media endpoint (medium quality variant)
    # No longer checking for metadata_json.webview_filename - all variants are dynamic
    webview_url = f"{base_url}/storage/media/{object_id}?variant=medium"
    if checksum:
        webview_url = f"{webview_url}&v={checksum}"

    return {
        "file_url": file_url,
        "thumbnail_url": thumbnail_url,
        "webview_url": webview_url,
    }


_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)+$")


def public_prefix() -> str:
    """Public path prefix this instance sits behind (#3862), e.g. "/svc/storage".

    On customer instances a reverse proxy mounts storage-api under a path;
    links built from scheme + host alone then hit the portal instead. The
    prefix comes from this instance's own configuration (STORAGE_URL_PREFIX),
    never from a request header a client could set. Unset or malformed -> "".
    """
    raw = os.getenv("STORAGE_URL_PREFIX", "").strip().rstrip("/")
    if not raw:
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    if not _PREFIX_RE.match(raw) or any(seg in (".", "..") for seg in raw.split("/")):
        return ""
    return raw


def _is_loopback_base(base: str) -> bool:
    """True when the base URL names a loopback host (127.0.0.0/8, ::1, localhost).

    #3865: services on the same machine call uvicorn directly
    (http://127.0.0.1:8002), past nginx; there the public prefix does not
    exist and must not be added. Decided by the host in the URL, not by the
    peer address: nginx also delivers over loopback.
    """
    try:
        host = (urlsplit(base).hostname or "").strip().lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def with_public_prefix(base: str) -> str:
    """Append the configured public prefix to an origin-style base URL once.

    Not for loopback bases (#3865), see _is_loopback_base.
    """
    base = (base or "").rstrip("/")
    prefix = public_prefix()
    if not prefix or base.endswith(prefix) or _is_loopback_base(base):
        return base
    return f"{base}{prefix}"


def _trusted_hosts() -> set:
    raw = os.getenv("STORAGE_TRUSTED_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def get_base_url_from_request(request: Request) -> str:
    """
    Extract base URL from FastAPI request.

    Args:
        request: FastAPI Request object

    Returns:
        Base URL (e.g., "https://api-storage.arkturian.com")
    """
    # Get scheme (http/https)
    scheme = request.url.scheme

    # Get host (includes port if non-standard)
    host = request.headers.get("host") or request.client.host

    # Check for X-Forwarded-* headers (for reverse proxy scenarios)
    forwarded_proto = request.headers.get("x-forwarded-proto")
    forwarded_host = request.headers.get("x-forwarded-host")

    if forwarded_proto:
        scheme = forwarded_proto
    # #2916: X-Forwarded-Host is client-controlled unless a proxy overwrites
    # it, and the result ends up in signed links (/storage/sign) and other
    # absolute URLs. Use it only when it names the same host as Host or is in
    # STORAGE_TRUSTED_HOSTS. With STORAGE_TRUSTED_HOSTS set, a host outside the
    # list falls back to STORAGE_BASE_URL.
    trusted = _trusted_hosts()
    if forwarded_host:
        fh = forwarded_host.split(",")[0].strip()
        if fh.lower() == (host or "").lower() or fh.lower() in trusted:
            host = fh
    if trusted and (host or "").strip().lower() not in trusted:
        fallback = os.getenv("STORAGE_BASE_URL", "").rstrip("/")
        if fallback:
            return with_public_prefix(fallback)

    # Clean scheme: remove any trailing slashes, backslashes, or colons
    if scheme:
        scheme = scheme.strip().rstrip(":/\\")

    # Clean up host: remove leading/trailing slashes or protocol prefixes
    if host:
        host = host.strip()
        # Remove leading slashes and backslashes
        host = host.lstrip("/\\")
        # Remove protocol if accidentally included
        if host.startswith("http://"):
            host = host[7:]
        elif host.startswith("https://"):
            host = host[8:]
        # Remove trailing slashes and backslashes
        host = host.rstrip("/\\")

    return with_public_prefix(f"{scheme}://{host}")
