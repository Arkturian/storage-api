"""Transfer the ownership of existing storage objects (#5584).

The admin route POST /admin/storage/eigentum (admin/routes.py) uses this. IDs,
bytes, `is_public`, metadata (`private_media`) and grants stay as they are; only
`owner_user_id` changes, and each change is written to `storage_eigentum_log`
in the same transaction.

Rules:
- Objects only of the named tenant. By ID list it is all or nothing.
- The target is a person the auth-api of this instance knows as active
  (`GET /api/v1/auth/users/privat?email=`, storage-api's service identity).
  Unknown -> ZielkontoUnbekannt; not answerable -> ZielkontoNichtPruefbar,
  nothing changes.
- Private stays private: encrypted objects are never moved (they belong to a
  private account or were stored encrypted on purpose), objects whose current
  owner is a private account are never moved, and a private target gets no
  plaintext objects.
- A missing storage user is created the regular way (storage/principals.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from models import StorageEigentumLog, StorageObject, User
from storage import principals

MAX_OBJEKTE = 1000

# email -> is the account private? Raises ZielkontoUnbekannt / ZielkontoNichtPruefbar.
Zielkonto = Callable[[str], Awaitable[bool]]


class EigentumFehler(Exception):
    def __init__(self, status: int, code: str, text: str, **daten):
        super().__init__(text)
        self.status = status
        self.code = code
        self.text = text
        self.daten = daten


class ZielkontoUnbekannt(Exception):
    pass


class ZielkontoNichtPruefbar(Exception):
    pass


@dataclass
class Ergebnis:
    owner_user_id: Optional[int]
    owner_email: str
    angelegt: bool
    uebertragen: List[Dict] = field(default_factory=list)
    unveraendert: List[int] = field(default_factory=list)
    dry_run: bool = False

    def als_dict(self) -> Dict:
        return {"owner_user_id": self.owner_user_id, "owner_email": self.owner_email,
                "benutzer_angelegt": self.angelegt, "dry_run": self.dry_run,
                "uebertragen": len(self.uebertragen), "objekte": self.uebertragen,
                "unveraendert": self.unveraendert}


def zielkonto_ueber_auth_api() -> Zielkonto:
    """The real check: storage-api's service identity asks the auth-api."""
    import httpx
    from storage.service_identity import ServiceIdentityUnavailable, shared

    ident = shared()

    async def pruefen(email: str) -> bool:
        try:
            base = ident.auth_api_base
            token = await ident.token()
        except ServiceIdentityUnavailable as exc:
            raise ZielkontoNichtPruefbar(f"no service identity ({exc})")
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"{base}/api/v1/auth/users/privat", params={"email": email},
                                headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise ZielkontoNichtPruefbar(f"auth-api {type(exc).__name__}")
        if r.status_code == 404:
            raise ZielkontoUnbekannt(email)
        if r.status_code != 200:
            raise ZielkontoNichtPruefbar(f"auth-api http {r.status_code}")
        try:
            return bool(r.json()["privat"])
        except (ValueError, KeyError, TypeError):
            raise ZielkontoNichtPruefbar("auth-api bad answer")

    return pruefen


def _auswahl(db: Session, tenant: str, link_id: Optional[str], ids: Optional[List[int]]) -> List[StorageObject]:
    if bool(link_id) == bool(ids):
        raise EigentumFehler(422, "auswahl_ungueltig", "name exactly one of link_id or ids")
    q = db.query(StorageObject).filter(StorageObject.tenant_id == tenant)
    if ids:
        wanted = list(dict.fromkeys(int(i) for i in ids))
        if len(wanted) > MAX_OBJEKTE:
            raise EigentumFehler(422, "zu_viele_objekte", f"at most {MAX_OBJEKTE} objects per call")
        objs = q.filter(StorageObject.id.in_(wanted)).order_by(StorageObject.id).all()
        fehlend = sorted(set(wanted) - {o.id for o in objs})
        if fehlend:
            raise EigentumFehler(404, "objekte_fehlen", "objects not found in this tenant; nothing changed",
                                 fehlend=fehlend)
        return objs
    objs = q.filter(StorageObject.link_id == link_id).order_by(StorageObject.id).limit(MAX_OBJEKTE + 1).all()
    if not objs:
        raise EigentumFehler(404, "keine_objekte", "no object of this tenant carries this link_id")
    if len(objs) > MAX_OBJEKTE:
        raise EigentumFehler(422, "zu_viele_objekte", f"more than {MAX_OBJEKTE} objects carry this link_id")
    return objs


async def _quellen_pruefen(objs: List[StorageObject], alt_emails: Dict[int, str], ziel: str,
                          konto: Zielkonto) -> None:
    """Review H2: objects of a private account never leave it.

    Machine accounts of storage itself (system@api, <tenant>@api) are not
    people and are not asked. Every other previous owner must be known to the
    auth-api: it answers 404 also for an inactive account and never says "not
    private" then (review H1 of dce8ea8), so unknown stops the transfer (422).
    Not answerable stops it too (503)."""
    for adresse in sorted(set(alt_emails.values()) - {ziel}):
        if principals.ist_maschinenkonto(adresse):
            continue
        try:
            privat = await konto(adresse)
        except ZielkontoUnbekannt:
            ids = [o.id for o in objs if alt_emails.get(o.owner_user_id) == adresse]
            raise EigentumFehler(422, "quelle_unbekannt",
                                 "a previous owner is unknown or inactive at the auth-api, so a private account "
                                 "cannot be ruled out; nothing changed", objekte=ids)
        except ZielkontoNichtPruefbar as exc:
            raise EigentumFehler(503, "quelle_nicht_pruefbar",
                                 f"a previous owner cannot be checked right now ({exc}); nothing changed")
        if privat:
            ids = [o.id for o in objs if alt_emails.get(o.owner_user_id) == adresse]
            raise EigentumFehler(422, "quelle_privat",
                                 "objects of a private account are never transferred; nothing changed", objekte=ids)


async def uebertragen(db: Session, *, tenant: str, owner_email: str, durch: str, zielkonto: Zielkonto,
                      link_id: Optional[str] = None, ids: Optional[List[int]] = None,
                      grund: Optional[str] = None, dry_run: bool = False) -> Ergebnis:
    tenant = (tenant or "").strip()
    if not tenant:
        raise EigentumFehler(422, "tenant_fehlt", "tenant is required")
    try:
        email = principals.kanonisch(owner_email)
    except principals.UngueltigeAdresse:
        raise EigentumFehler(422, "invalid_email", "owner_email must be a canonical e-mail address")
    objs = _auswahl(db, tenant, (link_id or "").strip() or None, ids)

    verschluesselt = [o.id for o in objs if getattr(o, "encrypted", False)]
    if verschluesselt:
        raise EigentumFehler(422, "verschluesselt_nicht_uebertragbar",
                             "encrypted objects are never transferred; nothing changed", objekte=verschluesselt)
    alt_emails = {u.id: u.email for u in db.query(User.id, User.email).filter(
        User.id.in_({o.owner_user_id for o in objs if o.owner_user_id is not None}))}
    await _quellen_pruefen(objs, alt_emails, email, zielkonto)
    try:
        ziel_privat = await zielkonto(email)
    except ZielkontoUnbekannt:
        raise EigentumFehler(422, "zielkonto_unbekannt",
                             "the auth-api of this instance knows no active person with this address")
    except ZielkontoNichtPruefbar as exc:
        raise EigentumFehler(503, "zielkonto_nicht_pruefbar",
                             f"the target account cannot be checked right now ({exc}); nothing changed")
    if ziel_privat:
        raise EigentumFehler(422, "privat_konto_unverschluesselt",
                             "the target is a private account; it receives no unencrypted objects")

    vorhanden = db.query(User).filter(User.email == email).first()
    erg = Ergebnis(owner_user_id=vorhanden.id if vorhanden else None, owner_email=email,
                   angelegt=vorhanden is None, dry_run=dry_run)

    if dry_run:
        for o in objs:
            if vorhanden is not None and o.owner_user_id == vorhanden.id:
                erg.unveraendert.append(o.id)
            else:
                erg.uebertragen.append({"id": o.id, "alt_owner_id": o.owner_user_id,
                                        "alt_owner_email": alt_emails.get(o.owner_user_id)})
        return erg

    try:
        ziel, angelegt = principals.sicherstellen(db, email, commit=False)
        erg.owner_user_id, erg.angelegt = ziel.id, angelegt
        jetzt = datetime.utcnow()
        grund_kurz = (grund or "").strip()[:300] or None
        for o in objs:
            if o.owner_user_id == ziel.id:
                erg.unveraendert.append(o.id)
                continue
            alt = o.owner_user_id
            db.add(StorageEigentumLog(object_id=o.id, tenant_id=o.tenant_id, alt_owner_id=alt,
                                      alt_owner_email=alt_emails.get(alt), neu_owner_id=ziel.id,
                                      neu_owner_email=ziel.email, durch=durch[:120], grund=grund_kurz, am=jetzt))
            o.owner_user_id = ziel.id
            erg.uebertragen.append({"id": o.id, "alt_owner_id": alt, "alt_owner_email": alt_emails.get(alt)})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return erg
