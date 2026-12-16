"""#3631: what a service key with a route profile may call.

A tenant key without a profile authenticates on most routes, so "this key is
for signing and grants" was only a label. A profile makes it a positive list,
enforced by the outermost middleware in main.py before auth or a handler runs.
An unknown profile name allows nothing.

Who holds which profile (read from the callers' code, 21.11.2026):
  portal-signer  cloud-api, media_signing.py
  post-signer    content-api, services/storage_signing.py
  ingest         comm-api, incoming attachments
  project-uploader  project-api, attachments in the Project Canvas (23.11.2026):
                 stores private files as its own machine account, binds them to
                 the project's agents and signs them for the Canvas, own objects only.
                 With aufgabe:* and publish_families=aufgabe (6725/I2) it also
                 publishes a person's or agent's own file to one aufgabe:<id>,
                 unbinds and drops it, and signs exactly those published files.
  youtube-uploader  youtube-api (#3958, Alex 25.11.2026): stores private
                 transcripts, frames and media as its own machine account, bound
                 to cloud-session:YouTube only, and lists its own objects as a
                 download cache. No sign, no delete, no grants.
  cloud-node     cloud-api on a node outside the core (studio, #4157, Cloud
                 27.11.2026): stores private and encrypted attachments and
                 history exports as its own machine account, reads and deletes
                 only those. No sign, no grants, no listing, nothing public.
  chat-signer    content-api for chat attachments (6689/I2, Alex 30.11.2026):
                 publishes a person's or an agent's own file to one chat:<kanal-id>,
                 unbinds it again, drops a deleted channel's bindings and is the
                 only key that signs chat: scopes (storage/scope_rules.py).
  ki-ablage      api-ai for results of private accounts (6701/I21, plan approved by
                 Alex): stores encrypted files X-On-Behalf-Of the owner, optionally
                 bound to an agent. The key is is_service only for that: it cannot
                 read, list, delete, sign or bind on its own, so the owner's files
                 stay closed to it. Plaintext or without X-On-Behalf-Of: 403.
  portal-dienst  cloud-api of a customer instance, private_media.py (#4821, Cloud
                 7f92e6b9 02.12.2026): the portal's private files of a person,
                 always X-On-Behalf-Of that person. Exactly the five calls
                 private_media makes: ensure the principal, store privately, read,
                 list, delete. No sign, no grants, no klartext-kopie (I32 stays
                 with the core), nothing public, nothing as its own account.
  rundgang       the nightly customer walk without AI on the core runners
                 (Projekt 54/I2, Cloud-Operator, #5661): stores private files
                 without expiry as its own machine account (week-sheet entries,
                 and on failure a screenshot bound to one agent), lists and reads
                 back only those. No sign, no delete, no grants, nothing public.
  pdf-themes-schreiber  the MCP gateway, only for callers with
                 storage:pdf-themes:schreiben (#5611, AuthAPI 7049): stores private
                 files into the reserved collection pdf-themes as its own machine
                 account, lists and reads them, deletes them. Writes nowhere else;
                 no other key writes there (storage/sammlungen.py).
  pdf-themes-leser  markdown-api of the instance (#5611): lists the collection
                 pdf-themes of its tenant with checksums, whoever stored the rows,
                 and reads their bytes, private ones included. Nothing else.
  referenz-wurzeln  cloud-api's customer onboarding (Projekt 67, I7/I11/I12;
                 FileSync 4b879e5e: one holder, cloud-api): reads, adds and
                 removes the runtime reference roots of a tenant
                 (storage/referenz_wurzeln.py). Only read-only Drive views below
                 STORAGE_REFERENCE_ROOT_PARENTS. No upload, no read of any object.
"""
import re
from typing import Callable, Iterable, Mapping, Optional

_OBJECT = r"/storage/objects/[0-9]+"

PORTAL_SIGNER = "portal-signer"
POST_SIGNER = "post-signer"
INGEST = "ingest"
PROJECT_UPLOADER = "project-uploader"
YOUTUBE_UPLOADER = "youtube-uploader"
CLOUD_NODE = "cloud-node"
CHAT_SIGNER = "chat-signer"
KI_ABLAGE = "ki-ablage"
PORTAL_DIENST = "portal-dienst"
RUNDGANG = "rundgang"
PDF_THEMES_SCHREIBER = "pdf-themes-schreiber"
PDF_THEMES_LESER = "pdf-themes-leser"
REFERENZ_WURZELN = "referenz-wurzeln"
PERSONEN_ABLAGE = "personen-ablage"  # #7056/#7057
_WURZEL = r"/storage/referenz-wurzeln/[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}"
# Profiles whose every call must act for a person (main.py, before any handler).
ON_BEHALF_REQUIRED = frozenset({PORTAL_DIENST, PERSONEN_ABLAGE})

ROUTE_PROFILES = {
    PORTAL_SIGNER: (
        ("POST", "/storage/sign"),
        ("POST", "/storage/sign/sitzung-ende"),  # 7038/I3
        ("POST", "/storage/grants/move"),
        ("POST", "/storage/grants/share"),
        ("POST", "/storage/grants/unshare"),
        ("POST", "/storage/grants/lookup"),
        ("POST", _OBJECT + "/share-link"),
        ("GET", _OBJECT + "/share-links"),
        ("DELETE", _OBJECT + "/share-links/[0-9]+"),
    ),
    POST_SIGNER: (
        ("POST", "/storage/sign"),
        ("POST", "/storage/grants/share"),
        ("POST", "/storage/grants/unshare"),
        ("POST", _OBJECT + "/grants"),
        ("DELETE", _OBJECT + "/grants"),
    ),
    INGEST: (
        ("POST", "/storage/upload"),
    ),
    PROJECT_UPLOADER: (
        ("POST", "/storage/upload"),
        ("PUT", "/storage/upload-stream"),  # #4329: large private files, streamed
        ("POST", "/storage/sign"),
        ("POST", _OBJECT + "/grants"),
        ("DELETE", _OBJECT + "/grants"),
        # 6725/I2: task attachments. A narrowed key may share only as the
        # publish step, unshare and drop only inside its own scopes.
        ("POST", "/storage/grants/share"),
        ("POST", "/storage/grants/unshare"),
        ("POST", "/storage/grants/drop"),
    ),
    YOUTUBE_UPLOADER: (
        ("POST", "/storage/upload"),
        ("GET", "/storage/list"),
    ),
    CHAT_SIGNER: (
        ("POST", "/storage/sign"),
        ("POST", "/storage/sign/sitzung-ende"),  # 7038/I3
        ("POST", "/storage/grants/share"),
        ("POST", "/storage/grants/unshare"),
        ("POST", "/storage/grants/drop"),
    ),
    CLOUD_NODE: (
        ("POST", "/storage/upload"),
        ("GET", _OBJECT),
        ("DELETE", _OBJECT),
        ("GET", r"/storage/media/[0-9]+"),
    ),
    KI_ABLAGE: (
        ("POST", "/storage/upload"),
    ),
    # #7056/#7057: a service that holds a person's token stores her file for
    # her (content-api for channels, drive-api for Drive). Nothing else.
    PERSONEN_ABLAGE: (
        ("POST", "/storage/principals/ensure"),
        ("POST", "/storage/upload"),
    ),
    PORTAL_DIENST: (
        ("POST", "/storage/principals/ensure"),
        ("POST", "/storage/upload"),
        ("GET", r"/storage/media/[0-9]+"),
        ("GET", "/storage/list"),
        ("DELETE", r"/storage/[0-9]+"),
    ),
    RUNDGANG: (
        ("POST", "/storage/upload"),
        ("GET", "/storage/list"),
        ("GET", r"/storage/media/[0-9]+"),
    ),
    PDF_THEMES_SCHREIBER: (
        ("POST", "/storage/upload"),
        ("GET", "/storage/list"),
        ("GET", r"/storage/media/[0-9]+"),
        ("DELETE", _OBJECT),
    ),
    PDF_THEMES_LESER: (
        ("GET", "/storage/list"),
        ("GET", r"/storage/media/[0-9]+"),
    ),
    REFERENZ_WURZELN: (
        ("GET", _WURZEL),
        ("PUT", _WURZEL),
        ("DELETE", _WURZEL),
    ),
}

_COMPILED = {
    name: tuple((method, re.compile(pattern)) for method, pattern in routes)
    for name, routes in ROUTE_PROFILES.items()
}

# The only form fields an ingest upload may carry. A positive list, so a field
# added to /storage/upload later is refused until someone decides otherwise.
_INGEST_FIELDS = {"file", "original_filename", "context", "is_public", "private", "reuse_existing", "grant_scope"}
_INGEST_SCOPE_PREFIXES = ("cloud-session:", "cloud-session-x:", "comm-message:")
# project-uploader binds to agents and to the scopes its key may sign, nothing else.
_PROJECT_SCOPE_PREFIXES = ("cloud-session:", "cloud-session-x:")
_INGEST_REFUSED_HEADERS = ("x-on-behalf-of", "x-compute-focal")
# youtube-uploader: the ingest fields plus what its download cache looks up by
# (collection_id, link_id) and the two AI switches, pinned to their defaults.
# reuse_existing may stay on: it only ever matches the caller's own objects.
_YOUTUBE_FIELDS = _INGEST_FIELDS | {"collection_id", "link_id", "ai_mode", "analyze"}
YOUTUBE_SCOPE = "cloud-session:YouTube"
_YOUTUBE_TAG_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")
# cloud-node: exactly the fields cloud-api sends (_upload_to_storage,
# _upload_verschluesselt). Agent scopes only, as for ingest.
_CLOUD_NODE_FIELDS = (_INGEST_FIELDS - {"original_filename"}) | {"collection_id", "ai_mode", "ttl_hours", "encrypted"}
_CLOUD_NODE_SCOPE_PREFIXES = ("cloud-session:", "cloud-session-x:")
# ki-ablage: an encrypted result for a person, optionally bound to her agent.
_KI_ABLAGE_FIELDS = _INGEST_FIELDS | {"encrypted", "ai_mode"}
_KI_ABLAGE_SCOPE_PREFIXES = ("cloud-session:", "cloud-session-x:")
# pdf-themes-schreiber: a private theme file into the reserved collection, nothing bound.
_PDF_THEMES_FIELDS = {"file", "original_filename", "context", "collection_id", "is_public", "private",
                      "reuse_existing", "ai_mode", "analyze"}
# rundgang: a private file without expiry, at most one agent may open it.
_RUNDGANG_FIELDS = _INGEST_FIELDS | {"ai_mode", "analyze"}
_RUNDGANG_SCOPE_RE = re.compile(r"cloud-session:[^\s,:]{1,80}")
# personen-ablage: the person's own private file, no AI, no expiry, no binding
# named by the caller (storage binds the person itself), at most 50 MB.
_PERSONEN_ABLAGE_FIELDS = {"file", "original_filename", "context", "is_public", "private", "reuse_existing",
                           "encrypted", "ai_mode", "analyze"}
PERSONEN_ABLAGE_MAX_BYTES = 50 * 1024 * 1024


def route_allowed(profile: str, method: str, path: str) -> bool:
    return any(m == method and p.fullmatch(path) for m, p in _COMPILED.get(profile, ()))


def ingest_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """Why this ingest upload is refused, or None. Runs before anything is stored."""
    return _private_upload_problem(
        form, headers, lambda scope: scope.startswith(_INGEST_SCOPE_PREFIXES),
        "grant_scope must be an agent or comm-message scope")


def project_scope_allowed(scope: str, own_scopes: Iterable[str]) -> bool:
    """A scope project-uploader may bind: an agent, or one its key may sign."""
    from storage.scope_rules import sign_scope_matches
    return scope.startswith(_PROJECT_SCOPE_PREFIXES) or sign_scope_matches(scope, own_scopes)


def project_upload_problem(form, headers: Mapping[str, str], own_scopes: Iterable[str]) -> Optional[str]:
    """Why this project-uploader upload is refused, or None. Runs before anything is stored."""
    own = set(own_scopes)
    return _private_upload_problem(
        form, headers, lambda scope: project_scope_allowed(scope, own),
        "grant_scope must be an agent scope or this key's own scope")


def youtube_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """Why this youtube-uploader upload is refused, or None. Runs before anything is stored."""
    problem = _private_upload_problem(
        form, headers, lambda scope: scope == YOUTUBE_SCOPE,
        f"grant_scope must be {YOUTUBE_SCOPE}", fields=_YOUTUBE_FIELDS, reuse_values=("true", "false", None))
    if problem:
        return problem
    if form.get("ai_mode", "none") != "none":
        return "ai_mode must be none"
    if form.get("analyze", "false") != "false":
        return "analyze must be false"
    for name in ("collection_id", "link_id"):
        value = form.get(name)
        if value is not None and not _YOUTUBE_TAG_RE.fullmatch(str(value)):
            return f"{name} must be 1-80 of A-Z a-z 0-9 . _ -"
    return None


def cloud_node_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """Why this cloud-node upload is refused, or None. Runs before anything is stored.

    Never public. private may be missing: cloud-api stores history exports
    with is_public=false only, which no anonymous or foreign caller reads."""
    problem = _private_upload_problem(
        form, headers, lambda scope: scope.startswith(_CLOUD_NODE_SCOPE_PREFIXES),
        "grant_scope must be an agent scope", fields=_CLOUD_NODE_FIELDS,
        private_values=("true", None))
    if problem:
        return problem
    if form.get("ai_mode", "none") != "none":
        return "ai_mode must be none"
    if form.get("encrypted", "false") not in ("true", "false"):
        return "encrypted must be true or false"
    ttl = form.get("ttl_hours")
    if ttl is not None and not re.fullmatch(r"[0-9]{1,6}", str(ttl)):
        return "ttl_hours must be a whole number of hours"
    value = form.get("collection_id")
    if value is not None and not _YOUTUBE_TAG_RE.fullmatch(str(value)):
        return "collection_id must be 1-80 of A-Z a-z 0-9 . _ -"
    return None


def ki_ablage_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """Why this ki-ablage upload is refused, or None. Runs before anything is stored.

    Always for a person (X-On-Behalf-Of) and always encrypted: the object
    belongs to her, and the key that stored it never reads it back."""
    if not (headers.get("x-on-behalf-of") or "").strip():
        return "X-On-Behalf-Of is required: this key stores only for a person"
    problem = _private_upload_problem(
        form, headers, lambda scope: scope.startswith(_KI_ABLAGE_SCOPE_PREFIXES),
        "grant_scope must be an agent scope", fields=_KI_ABLAGE_FIELDS,
        refused_headers=("x-compute-focal",))
    if problem:
        return problem
    if form.get("encrypted") != "true":
        return "encrypted must be true"
    if form.get("ai_mode", "none") != "none":
        return "ai_mode must be none"
    return None


def personen_ablage_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """Why this personen-ablage upload is refused, or None. Runs before anything is stored.

    Always for a person (X-On-Behalf-Of): private, without AI, without expiry.
    No grant_scope: the storage-api binds the person's own cloud-user scope."""
    if not (headers.get("x-on-behalf-of") or "").strip():
        return "X-On-Behalf-Of is required: this key stores only for a person"
    problem = _private_upload_problem(
        form, headers, lambda scope: False, "grant_scope is not allowed",
        fields=_PERSONEN_ABLAGE_FIELDS, reuse_values=("false", None),
        refused_headers=("x-compute-focal", "x-caller-person", "x-caller-tenant"))
    if problem:
        return problem
    if form.get("encrypted", "false") not in ("true", "false"):
        return "encrypted must be true or false"
    if form.get("ai_mode", "none") != "none":
        return "ai_mode must be none"
    if form.get("analyze", "false") not in ("false", "False", "0"):
        return "analyze is not allowed"
    return None


def rundgang_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """Why this rundgang upload is refused, or None. Runs before anything is stored.

    No ttl_hours field: what the walk stores stays until someone deletes it."""
    problem = _private_upload_problem(
        form, headers, lambda scope: bool(_RUNDGANG_SCOPE_RE.fullmatch(scope)),
        "grant_scope must be one agent scope cloud-session:<Agent>", fields=_RUNDGANG_FIELDS)
    if problem:
        return problem
    scopes = form.get("grant_scope")
    if scopes is not None and len([p for p in str(scopes).split(",") if p.strip()]) > 1:
        return "grant_scope must be one agent scope cloud-session:<Agent>"
    if form.get("ai_mode", "none") != "none":
        return "ai_mode must be none"
    if form.get("analyze", "false") != "false":
        return "analyze must be false"
    return None


def pdf_themes_upload_problem(form, headers: Mapping[str, str], collection: str) -> Optional[str]:
    """#5611: the theme writer stores a private file into its collection, nothing else."""
    problem = _private_upload_problem(
        form, headers, lambda scope: False, "grant_scope is not allowed", fields=_PDF_THEMES_FIELDS,
        refused_headers=_INGEST_REFUSED_HEADERS)
    if problem:
        return problem
    if form.get("collection_id") != collection:
        return f"collection_id must be {collection}"
    if form.get("ai_mode", "none") != "none":
        return "ai_mode must be none"
    if form.get("analyze", "false") != "false":
        return "analyze must be false"
    return None


def _private_upload_problem(form, headers: Mapping[str, str], scope_ok: Callable[[str], bool],
                            scope_error: str, fields=_INGEST_FIELDS,
                            reuse_values=("false",), private_values=("true",),
                            refused_headers=_INGEST_REFUSED_HEADERS) -> Optional[str]:
    for header in refused_headers:
        if headers.get(header) is not None:
            return f"header not allowed: {header}"
    names = [name for name, _ in form.multi_items()]
    if len(names) != len(set(names)):
        return "a form field was sent twice"
    unknown = sorted(set(names) - set(fields))
    if unknown:
        return f"form field not allowed: {unknown[0]}"
    if "file" not in names or isinstance(form.get("file"), str):
        return "a file is required"
    if form.get("is_public", "false") != "false":
        return "is_public must be false"
    if form.get("private") not in private_values:
        return "private must be true"
    if form.get("reuse_existing") not in reuse_values:
        return "reuse_existing must be false"
    scopes = form.get("grant_scope")
    if scopes is not None:
        parts = [part.strip() for part in str(scopes).split(",") if part.strip()]
        if not parts or not all(scope_ok(part) for part in parts):
            return scope_error
    return None


def portal_dienst_upload_problem(form, headers: Mapping[str, str]) -> Optional[str]:
    """#4821: the portal stores a person's file privately, never public, never as itself."""
    if not (headers.get("x-on-behalf-of") or "").strip():
        return "this key stores only on behalf of a person (X-On-Behalf-Of)"
    if form.get("private") != "true":
        return "private must be true"
    if form.get("is_public", "false") not in ("false", "False", "0"):
        return "is_public is not allowed"
    if form.get("visibility_level"):
        return "visibility_level is not allowed"
    return None
