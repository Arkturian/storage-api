"""The media type of a stored file, and which kinds wait for a safety check (#6777).

Clients choose the MIME text they send, with parameters, spaces and capitals
("Application/XHTML+XML; charset=utf-8"). Every decision compares the bare
type, never the stored text (#6799, M1)."""
from __future__ import annotations

from typing import Optional

# Documents a browser may execute. They never pass unchecked.
AKTIV = frozenset({
    "text/html", "application/xhtml+xml", "application/javascript", "application/x-javascript",
    "text/javascript", "application/ecmascript", "text/ecmascript",
})
_AKTIVE_ENDUNGEN = (".html", ".htm", ".xhtml", ".xht", ".js", ".mjs", ".svg", ".svgz")

_3D = frozenset({"application/octet-stream", "application/x-3ds"})
_3D_ENDUNGEN = (".glb", ".gltf", ".obj", ".fbx", ".dae", ".3ds", ".stl", ".blend", ".usdz")

# Kinds the pipeline has no check for and that a browser does not execute.
# A list of what may pass, not of what must wait: an unknown type stays blocked.
_OHNE_PRUEFUNG = frozenset({
    "application/pdf", "application/zip", "application/x-zip-compressed", "application/gzip", "application/x-gzip",
    "application/x-tar", "application/x-7z-compressed", "application/vnd.rar", "application/x-rar-compressed",
    "application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint", "application/rtf",
    "application/epub+zip", "application/x-ply", "application/x-blender",
})
_OHNE_PRUEFUNG_PRAEFIXE = ("model/", "font/", "application/vnd.openxmlformats-officedocument.",
                           "application/vnd.oasis.opendocument.")


def medientyp(mime_type: Optional[str]) -> str:
    """The bare type: without parameters, trimmed, lower case ("" if none)."""
    return (mime_type or "").split(";", 1)[0].strip().lower()


def ist_bild_oder_video(mime_type: Optional[str]) -> bool:
    return medientyp(mime_type).startswith(("image/", "video/"))


def ist_medium_oder_aktiv(mime_type: Optional[str]) -> bool:
    mt = medientyp(mime_type)
    return mt.startswith(("image/", "video/", "audio/")) or mt in AKTIV


def ist_3d(mime_type: Optional[str], filename: Optional[str]) -> bool:
    """3D model by type or name (some servers send no proper type for them)."""
    mt = medientyp(mime_type)
    return mt.startswith("model/") or mt in _3D or (filename or "").strip().lower().endswith(_3D_ENDUNGEN)


def wartet_auf_pruefung(mime_type: Optional[str], filename: Optional[str]) -> bool:
    """Whether a public file of this kind must wait for a verdict ("pending", 451).

    False only for known kinds without a check; nothing would ever lift the
    wait for those. Type and name must both be harmless."""
    if ist_medium_oder_aktiv(mime_type) or (filename or "").strip().lower().endswith(_AKTIVE_ENDUNGEN):
        return True
    mt = medientyp(mime_type)
    if mt in _OHNE_PRUEFUNG or mt.startswith(_OHNE_PRUEFUNG_PRAEFIXE):
        return False
    # octet-stream says nothing, and a missing type neither: then the 3D name or
    # the fact that a browser only downloads it decides.
    return not (mt in _3D or (not mt and ist_3d(mt, filename)))
