#!/usr/bin/env python3
"""Route-profile keys for services of this instance (#4359).

Subcommands
  create --profile P --tenant T [--scope S ...] [--publish KIND ...] --label L --env-file F --var NAME [--rotate]
      Make sure NAME in F holds an active key of profile P for tenant T.
      Writes the value only into F (0600 for a new file, backup next to an
      existing one). Run again: nothing changes. --rotate replaces the key
      in F and deactivates the old one.
  list [--tenant T]
      Profile keys with fingerprint, length, scopes and state.
  revoke --fp FINGERPRINT
      Deactivate one active profile key (12 hex of its sha256).

Output is one JSON object per line. Exit 0 = done, 2 = refused (field
"code"), 1 = error. Never prints a key value.

Run it with the service's own environment (at least DATABASE_URL), from the
deployed directory and its venv. Load env files with `set -a; . FILE`, never
with `env $(cat FILE)`: that puts secrets into a command line. docs/INSTANZ.md
has the full call.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path
from typing import Callable, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Some modules print start-up banners. stdout carries only the JSON result,
# so the customer run can parse it; banners go to stderr.
with contextlib.redirect_stdout(sys.stderr):
    from storage.env_file import EnvFile  # noqa: E402
    from storage.service_keys import KeyInfo, ServiceKeyError, ServiceKeyService  # noqa: E402


def _key(info: KeyInfo) -> dict:
    return {"rowid": info.rowid, "tenant": info.tenant_id, "profile": info.route_profile,
            "scopes": list(info.scopes), "publish": list(info.publish), "label": info.label, "active": info.is_active,
            "fingerprint": info.fingerprint, "length": info.length,
            "last_used_at": info.last_used_at.isoformat() if info.last_used_at else None}


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--profile", required=True)
    c.add_argument("--tenant", required=True)
    c.add_argument("--scope", action="append", default=[])
    c.add_argument("--publish", action="append", default=[])
    c.add_argument("--label", required=True)
    c.add_argument("--env-file", required=True)
    c.add_argument("--var", required=True)
    c.add_argument("--rotate", action="store_true")
    ls = sub.add_parser("list")
    ls.add_argument("--tenant")
    r = sub.add_parser("revoke")
    r.add_argument("--fp", required=True)
    return p


def _default_session():
    with contextlib.redirect_stdout(sys.stderr):
        from database import SessionLocal
    return SessionLocal()


def main(argv: Optional[Sequence[str]] = None, session_factory: Optional[Callable] = None,
         out=None) -> int:
    out = out or sys.stdout
    args = _parser().parse_args(argv)
    db = (session_factory or _default_session)()

    def emit(obj: dict) -> None:
        out.write(json.dumps(obj, ensure_ascii=False) + "\n")

    try:
        svc = ServiceKeyService(db)
        if args.cmd == "create":
            EnvFile.check_name(args.var)
            res = svc.create(profile=args.profile, tenant_id=args.tenant, scopes=args.scope,
                             label=args.label, env_file=EnvFile(Path(args.env_file)), var=args.var,
                             rotate=args.rotate, publish=args.publish)
            emit({"action": res.action, "var": args.var, "env_file": args.env_file,
                  "backup": str(res.backup) if res.backup else None, "key": _key(res.key),
                  "deactivated": _key(res.deactivated) if res.deactivated else None})
        elif args.cmd == "list":
            for info in svc.list(args.tenant):
                emit(_key(info))
        else:
            emit({"action": "revoked", "key": _key(svc.revoke(args.fp))})
        return 0
    except ServiceKeyError as exc:
        emit({"action": "refused", "code": exc.code, "error": str(exc)})
        return 2
    except ValueError as exc:
        emit({"action": "refused", "code": "invalid_argument", "error": str(exc)})
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
