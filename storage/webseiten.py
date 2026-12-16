"""Drive areas meant for web pages: public without an agent step (#6443 part 2/3).

A customer puts a file into the web page area of his project; that is the
order to publish it. FileSync marks such an area in the root-owned assignment
of its read-only view (Projekt 67 / I11):

    /etc/opencloud-views.d/<binding>.json = {"mandant", "space_id", "sicht", "art": "webseite"}

Every 5 minutes (``python -m storage.webseiten``, timer storage-webseiten-sync)
storage mirrors each such view with the folder sync of storage.opencloud, so
the objects follow their files by OpenCloud id, and then:

* a present file is public, through the same abuse check as any public upload;
  a video is transcoded (no AI, ai_mode none);
* a file deleted in the Drive is marked missing after two complete walks: 410
  for everybody, the stream is blocked;
* what goes out carries neither place nor device (storage.metadaten): a file
  that cannot be cleaned is not published;
* a file deleted and created again under the same name (a new id) is taken
  over by the old object, so the link on the page keeps working;
* an area that loses ``art: webseite`` (or its assignment) turns its objects
  private at the next run.

Without ``art`` an area stays private, as before. An unknown value counts as
private and is logged. Only assignments that root owns and nobody else may
write count (the agents on the core run as other users), only for mounted
views below OPENCLOUD_VIEWS_ROOT, never for a personal drive. No request can
make an area public.
"""
from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from storage import opencloud, references, sicht_beleg

logger = logging.getLogger(__name__)

ART = "webseite"
PREFIX = "webseite:"
CACHE_SEKUNDEN = 300   # deleted in the Drive = off the net within minutes, also in browsers


def ablage_mandant() -> str:
    """Tenant column of the objects. It must be the tenant of the MCP gateway's
    key: a list through the gateway starts there, the customer's own files are
    then told apart by origin_tenant (storage.tenant_wall). Anywhere else the
    customer's agent never finds the address of its own file."""
    return os.getenv("STORAGE_WEBSEITEN_TENANT", "").strip() or os.getenv("DEFAULT_TENANT_ID", "arkturian")


def ist_webseite(obj) -> bool:
    return str(getattr(obj, "collection_id", None) or "").startswith(PREFIX)


def ausgelieferte_groesse(obj) -> Optional[int]:
    """Size of the bytes GET sends (HEAD must agree); None if not known yet."""
    from storage import metadaten
    quelle = references.path_at_read(obj)
    fertig = metadaten.fertige_datei(obj, quelle) if quelle is not None else None
    try:
        return fertig.stat().st_size if fertig is not None else None
    except OSError:
        return None


@dataclass
class Bereich:
    name: str
    sicht: Path
    mandant: str
    space_id: str

    @property
    def sammlung(self) -> str:
        return PREFIX + self.name


def _vertraute_uids():
    from storage import referenz_wurzeln
    return referenz_wurzeln._VERTRAUTE_UIDS


def bereiche(fehler: Optional[List[str]] = None) -> List[Bereich]:
    """The web page areas from the trusted assignments; problems go to `fehler`."""
    fehler = fehler if fehler is not None else []
    raw = os.getenv("STORAGE_REFERENCE_VIEW_OWNERS_DIR", "").strip()
    if not raw or not Path(raw).is_dir():
        return []
    wurzel = opencloud.views_root()
    out = []
    for datei in sorted(Path(raw).glob("*.json")):
        try:
            st = datei.lstat()
            daten = json.loads(datei.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            fehler.append(f"{datei.name}: not readable ({type(exc).__name__})")
            continue
        if not isinstance(daten, dict) or "art" not in daten:
            continue   # an ordinary, private area
        if daten.get("art") != ART:
            fehler.append(f"{datei.name}: unknown art {daten.get('art')!r}, the area stays private")
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid not in _vertraute_uids() or st.st_mode & 0o022:
            fehler.append(f"{datei.name}: not a root-owned file or writable by others, not published")
            continue
        sicht = Path(str(daten.get("sicht") or ""))
        mandant = str(daten.get("mandant") or "")
        space = str(daten.get("space_id") or "").split("$")[-1].lower()
        if (sicht.name != datei.stem or sicht.parent != wurzel or references.is_personal_drive(sicht)
                or not references.TENANT_NAME_RE.fullmatch(mandant)):
            fehler.append(f"{datei.name}: sicht, mandant or space_id not allowed")
            continue
        if sicht_beleg.zuordnung_belegt(sicht, [mandant]) is None:
            # #6799: never publish files of a wrong or writable mount
            fehler.append(f"{datei.name}: view is not mounted read-only with its space, nothing changes")
            continue
        out.append(Bereich(datei.stem, sicht, mandant, space))
    return out


@dataclass
class Bericht:
    bereich: str
    angelegt: List[int] = field(default_factory=list)
    oeffentlich: List[int] = field(default_factory=list)
    uebernommen: List[int] = field(default_factory=list)
    entzogen: List[int] = field(default_factory=list)
    privat: List[int] = field(default_factory=list)
    fehler: List[str] = field(default_factory=list)

    def als_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("bereich", "angelegt", "oeffentlich", "uebernommen", "entzogen", "privat", "fehler")}


def _systemnutzer(db) -> int:
    from models import User
    u = db.query(User).filter(User.email == "system@api").first()
    if u is None:
        raise RuntimeError("system@api user missing")
    return u.id


def _privat(db, obj) -> bool:
    if not obj.is_public and (obj.metadata_json or {}).get("private_media"):
        return False
    obj.is_public = False
    md = dict(obj.metadata_json or {})
    md["private_media"] = True
    obj.metadata_json = md
    db.commit()
    return True


def _uebernehmen(db, bereich: Bereich, tenant: str) -> List[int]:
    """A file with a new id at the path of an object whose own id is gone from
    the view (deleted and created again): the object takes the new file."""
    from models import StorageObject
    objekte = (db.query(StorageObject)
               .filter(StorageObject.collection_id == bereich.sammlung, StorageObject.tenant_id == tenant,
                       StorageObject.opencloud_file_id.isnot(None)).all())
    if not objekte:
        return []
    fehler: List[str] = []
    da: Dict[str, Path] = {}
    for p in opencloud.iter_files(bereich.sicht, fehler):
        fid = opencloud.file_id(p)
        if fid:
            da[fid] = p
    if fehler:
        return []
    bekannt = {o.opencloud_file_id for o in objekte}
    neu_am_pfad = {str(p): fid for fid, p in da.items() if fid not in bekannt}
    out = []
    for o in objekte:
        if o.opencloud_file_id in da:
            continue
        fid = neu_am_pfad.pop(o.reference_path, None)
        if fid:
            o.opencloud_file_id = fid
            out.append(o.id)
    if out:
        db.commit()
    return out


async def abgleichen(db, bereich: Bereich) -> Bericht:
    from models import StorageObject

    bericht = Bericht(bereich.name)
    tenant = ablage_mandant()
    try:
        binding = opencloud.parse_binding({
            "name": bereich.name, "path": str(bereich.sicht), "space_id": bereich.space_id,
            "collection_id": bereich.sammlung, "tenant_id": tenant, "owner_user_id": _systemnutzer(db),
            "ai_mode": "none", "is_public": False})
    except opencloud.BindingError as exc:
        bericht.fehler.append(str(exc))
        return bericht
    bericht.uebernommen = _uebernehmen(db, bereich, tenant)
    rep = await opencloud.sync_binding(binding, db)
    bericht.angelegt, bericht.fehler = list(rep.created), bericht.fehler + rep.errors
    bericht.entzogen = list(rep.missing)
    neue_bytes = set(rep.created) | set(rep.changed) | set(rep.restored) | set(bericht.uebernommen)

    ids = [i for (i,) in db.query(StorageObject.id).filter(StorageObject.collection_id == bereich.sammlung,
                                                           StorageObject.tenant_id == tenant)]
    for oid in ids:
        obj = db.get(StorageObject, oid)
        try:
            if await _veroeffentlichen(db, bereich, obj, neu=oid in neue_bytes):
                bericht.oeffentlich.append(oid)
        except Exception as exc:  # one object must not stop the area; the run still ends with an error
            db.rollback()
            logger.exception("web page file %s of %s failed", oid, bereich.name)
            bericht.fehler.append(f"object {oid}: {type(exc).__name__}: {exc}")
    return bericht


async def _veroeffentlichen(db, bereich: Bereich, obj, *, neu: bool) -> bool:
    """Bring one object in line with its present file. True if it became public now."""
    from storage import abuse_check
    from storage.transcoding_helper import enqueue_transcoding

    if obj.origin_tenant != bereich.mandant:
        obj.origin_tenant = bereich.mandant
        db.commit()
    if obj.reference_state == opencloud.STATE_MISSING:
        return False   # stays public: everybody gets 410, the stream is blocked
    if neu and obj.abuse_status not in ("hit", "held"):
        obj.abuse_status = None   # new bytes: the old verdict says nothing
        db.commit()
    veroeffentlicht = False
    quelle = references.path_at_read(obj)
    if quelle is not None and (not obj.is_public or neu):
        from storage import metadaten
        try:
            metadaten.saubere_datei(obj, quelle)   # built now, not at the first visitor
        except metadaten.BereinigungFehler:
            _privat(db, obj)
            raise
    if not obj.is_public or neu:
        md = dict(obj.metadata_json or {})
        md.pop("private_media", None)
        obj.metadata_json = md
        db.commit()
        if abuse_check.enforcing():
            await abuse_check.request_public(db, obj, "webseite")
        elif not obj.is_public:
            obj.is_public = True
            db.commit()
        veroeffentlicht = bool(obj.is_public)
    # no status yet: never queued, e.g. because the queue was down in an earlier run
    if (obj.mime_type or "").startswith("video/") and (neu or obj.transcoding_status in (None, "nicht_eingerichtet")):
        if quelle is not None:
            enqueue_transcoding(obj.id, quelle)
    return veroeffentlicht


async def privat_ohne_bereich(db, aktiv: List[Bereich]) -> List[int]:
    """Objects of web page areas that are no longer marked so turn private."""
    from models import StorageObject
    namen = {b.sammlung for b in aktiv}
    out = []
    for obj in db.query(StorageObject).filter(StorageObject.collection_id.like(PREFIX + "%"),
                                              StorageObject.is_public.is_(True)):
        if obj.collection_id not in namen and _privat(db, obj):
            out.append(obj.id)
    return out


async def alle_abgleichen(db) -> dict:
    fehler: List[str] = []
    aktiv = bereiche(fehler)
    out = {"bereiche": [], "privat_gestellt": [], "fehler": fehler}
    for b in aktiv:
        r = await abgleichen(db, b)
        logger.info("webseiten sync %s", r.als_dict())
        out["bereiche"].append(r.als_dict())
    # a view that is only not mounted right now keeps its objects as they are
    gesperrt = {f.split(":")[0][:-5] for f in fehler if "not mounted" in f}
    stehen = aktiv + [Bereich(n, Path(), "", "") for n in gesperrt]
    out["privat_gestellt"] = await privat_ohne_bereich(db, stehen)
    return out


def _main() -> int:  # pragma: no cover - thin CLI wrapper
    import asyncio

    from database import SessionLocal

    db = SessionLocal()
    try:
        out = asyncio.run(alle_abgleichen(db))
    finally:
        db.close()
    print(json.dumps(out, indent=2))
    return 1 if out["fehler"] or any(b["fehler"] for b in out["bereiche"]) else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
