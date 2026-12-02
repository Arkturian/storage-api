#!/usr/bin/env python3
"""#4764: service key of the cloud-api on a customer instance, created once by hand.

Decision Cloud 7f92e6b9 (02.12.2026): neoit and hafner get the cloud-api's
service key now, before the customer run creates it with the profile
``portal-dienst``. Rights as narrow as the storage-api of today allows, at
most like the key on P3: ``is_service=1`` and ``may_assert_origin=1``, no
route profile (storage-api 8ea25abe knows no ``portal-dienst``, and an
unknown profile allows nothing), no ``may_assert_mensch``, no signing, no
``acts_as_email``.

Run in the storage-api directory of the instance, with its venv:

    venv/bin/python scripts/portal_dienst_hand_4764.py --tenant <t> \
        --env-file <env file of the cloud-api> [--var STORAGE_SERVICE_API_KEY] [--probelauf]

stdout carries exactly one JSON line: action (would_create | created |
unchanged), rowid, tenant, fingerprint (sha256, 12 hex) and length. The value
never appears in output, log or argv. Exit 2 with ``code`` on refusal, then
nothing is written.

- unchanged: the variable already holds an active key of this tenant with
  ``is_service`` and ``may_assert_origin`` (for example the key on P3).
- refused (var_in_use): the variable holds anything else.
- created: a new row, the value written atomically into the env file (mode
  of an existing file kept, a new file 0600; backup next to it, restored if
  the commit fails).

Way back: deactivate the row (is_active=0) by rowid with the storage-api's
own model, and restore the env file from the backup. The customer run with
``portal-dienst`` later narrows this very row to the profile (#4764).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

with contextlib.redirect_stdout(sys.stderr):
    from storage.env_file import EnvFile  # noqa: E402
    from storage.service_keys import ServiceKeyError, fingerprint, _KEY_BYTES  # noqa: E402

LABEL = "cloud-api portal-dienst von Hand (#4764, Cloud 7f92e6b9); Kundenlauf stellt auf Profil portal-dienst um"


def _rowid(db, value: str):
    """SQLite rowid of the row with this key, None on other databases (as service_keys.py)."""
    if db.bind is None or db.bind.dialect.name != "sqlite":
        return None
    from sqlalchemy import text

    res = db.execute(text("SELECT rowid FROM tenant_api_keys WHERE api_key = :k"), {"k": value}).first()
    return res[0] if res else None


def _row_out(db, action: str, row, value: str) -> dict:
    return {"action": action, "rowid": _rowid(db, value), "tenant": row.tenant_id,
            "fingerprint": fingerprint(value), "length": len(value)}


def run(db, *, tenant: str, env_file: EnvFile, var: str, probelauf: bool, token) -> dict:
    from models import Tenant, TenantAPIKey

    EnvFile.check_name(var)
    if db.query(Tenant).filter(Tenant.id == tenant).one_or_none() is None:
        raise ServiceKeyError("tenant_unknown", f"tenant {tenant!r} does not exist on this instance")
    current = env_file.get(var)
    if current is not None:
        row = (db.query(TenantAPIKey)
               .filter(TenantAPIKey.api_key == current, TenantAPIKey.is_active.is_(True)).one_or_none())
        if (row is not None and row.tenant_id == tenant and bool(row.is_service)
                and bool(getattr(row, "may_assert_origin", False))):
            return _row_out(db, "unchanged", row, current)
        raise ServiceKeyError("var_in_use", f"{var} already holds a value that is not an active service key "
                                            "of this tenant with may_assert_origin; nothing changed")
    if probelauf:
        return {"action": "would_create", "rowid": None, "tenant": tenant, "fingerprint": None, "length": None}

    value = token()
    row = TenantAPIKey(api_key=value, tenant_id=tenant, label=LABEL, is_active=True, is_service=True,
                       may_assert_origin=True)
    db.add(row)
    try:
        db.flush()
        backup = env_file.set(var, value)
    except Exception:
        db.rollback()
        raise
    try:
        db.commit()
    except Exception:
        db.rollback()
        env_file.restore(backup)
        raise
    return _row_out(db, "created", row, value)


def main(argv=None, db_factory=None, out=None, token=None) -> int:
    import secrets

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tenant", required=True)
    p.add_argument("--env-file", required=True)
    p.add_argument("--var", default="STORAGE_SERVICE_API_KEY")
    p.add_argument("--probelauf", action="store_true", help="only report what would happen, write nothing")
    a = p.parse_args(argv)
    out = out or sys.stdout
    if db_factory is None:
        def db_factory():
            with contextlib.redirect_stdout(sys.stderr):
                from database import SessionLocal
            return SessionLocal()
    db = db_factory()
    try:
        res = run(db, tenant=a.tenant.strip(), env_file=EnvFile(Path(a.env_file)), var=a.var,
                  probelauf=a.probelauf, token=token or (lambda: secrets.token_urlsafe(_KEY_BYTES)))
    except ServiceKeyError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}), file=out)
        return 2
    finally:
        db.close()
    print(json.dumps(res), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
