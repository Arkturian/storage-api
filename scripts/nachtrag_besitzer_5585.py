"""#5585: bind the files of an agent to its human owner (backfill).

Behind the MCP gateway an agent's uploads belong to system@api and carry an
upload binding to the agent's scope (cloud-session:<name>). Their human owner
could therefore never delete them. storage-api now lets a person delete what
is bound to cloud-user:<id> with granted_via "upload" or "nachtrag-5585"
(routes.BESITZ_VIA). New uploads get that binding from the gateway
(X-Caller-Person from owner_id). This script adds it for the files already
stored, under the conditions Cloud set on #5585 (10.12.2026):

* Owner from owner_id only (the list of AuthAPI, column owner_email resolved
  from owner_id). Agents without owner are left out.
* Only files uploaded since the current owner holds the agent (seit_utc).
  Earlier files stay unbound; for an agent whose start is only a lower bound
  (grundlage spaetestens_seit_beginn_protokoll) that means: only since that
  bound. Nothing goes to an owner for a time it cannot be shown he held it.
* Dry run first, printing counts per owner and agent, plus what was left out.

It never deletes or changes an existing binding. --undo removes exactly the
rows it added (granted_via = nachtrag-5585).

Usage (as the storage-api user, from the live directory):
    python scripts/nachtrag_besitzer_5585.py --csv besitzer.csv            # dry run
    python scripts/nachtrag_besitzer_5585.py --csv besitzer.csv --apply
    python scripts/nachtrag_besitzer_5585.py --undo
Output is one JSON object; it names owners by owner_id, never by address.
"""
from __future__ import annotations

import argparse
import csv
import contextlib
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

with contextlib.redirect_stdout(sys.stderr):
    from models import MediaGrant, StorageObject, User  # noqa: E402

VIA = "nachtrag-5585"
SKIP_GRUNDLAGEN = {"ohne_owner_id"}


def _scopes(agent: str) -> List[str]:
    return [f"cloud-session:{agent}", "cloud-session-x:" + agent.encode("utf-8").hex()]


def _seit(raw: str) -> Optional[datetime]:
    raw = (raw or "").strip()
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.replace(tzinfo=None)  # storage_objects.created_at is naive UTC


def _system_id(db) -> int:
    row = db.query(User.id).filter(User.email == "system@api").first()
    return int(row[0]) if row else 0


def plan(db, rows: Iterable[Dict[str, str]], apply: bool = False) -> dict:
    """Add (apply=True) or only count the owner bindings; returns the summary."""
    with contextlib.redirect_stdout(sys.stderr):  # start-up banners stay out of the JSON
        from storage import principals

    by_owner: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    agents: Dict[str, dict] = {}
    left_out: List[dict] = []
    added = 0
    system_id = _system_id(db)
    for r in rows:
        agent = (r.get("agent") or "").strip()
        owner_id = (r.get("owner_id") or "").strip()
        email = (r.get("owner_email") or "").strip().lower()
        grundlage = (r.get("grundlage") or "").strip()
        if not agent:
            continue
        if grundlage in SKIP_GRUNDLAGEN or not owner_id or not email:
            left_out.append({"agent": agent, "grund": grundlage or "ohne_owner_id"})
            continue
        seit = _seit(r.get("seit_utc", ""))
        if seit is None:
            left_out.append({"agent": agent, "grund": "seit_unbekannt"})
            continue
        uploads = (db.query(MediaGrant.object_id, StorageObject.created_at)
                   .join(StorageObject, StorageObject.id == MediaGrant.object_id)
                   .filter(MediaGrant.scope.in_(_scopes(agent)), MediaGrant.granted_via == "upload")
                   .all())
        neu = [oid for oid, at in uploads if at is not None and at >= seit]
        vorher = len(uploads) - len(neu)
        person = db.query(User).filter(User.email == email).first()
        person_neu = person is None
        if apply and person is None and neu:
            person, _ = principals.sicherstellen(db, email)
        scope = f"cloud-user:{int(person.id)}" if person is not None else None
        bound = 0
        for oid in sorted(set(neu)):
            if scope and db.query(MediaGrant.id).filter(MediaGrant.object_id == oid,
                                                         MediaGrant.scope == scope).first():
                continue  # already bound to the person (upload or earlier run)
            bound += 1
            if apply:
                db.add(MediaGrant(object_id=oid, scope=scope, granted_by_user_id=system_id, granted_via=VIA))
        if apply and bound:
            db.commit()
            added += bound
        agents[agent] = {"owner_id": owner_id, "grundlage": grundlage, "seit_utc": r.get("seit_utc"),
                         "binden": bound, "vor_seit_ausgelassen": vorher,
                         "person_neu": person_neu}
        by_owner[owner_id]["binden"] += bound
        by_owner[owner_id]["vor_seit_ausgelassen"] += vorher
        by_owner[owner_id]["agenten"] += 1
    known = {s for a in agents for s in _scopes(a)} | {s for x in left_out for s in _scopes(x["agent"])}
    fremd = (db.query(MediaGrant.scope).filter(MediaGrant.granted_via == "upload",
                                               MediaGrant.scope.like("cloud-session%")).distinct().all())
    ohne_liste = sorted(s[0] for s in fremd if s[0] not in known)
    return {"modus": "apply" if apply else "probelauf", "hinzugefuegt": added,
            "binden_gesamt": sum(a["binden"] for a in agents.values()),
            "vor_seit_ausgelassen_gesamt": sum(a["vor_seit_ausgelassen"] for a in agents.values()),
            "je_besitzer": {k: dict(v) for k, v in sorted(by_owner.items())},
            "je_agent": dict(sorted(agents.items())),
            "ausgelassen": left_out,
            "agentenbereiche_ohne_liste": len(ohne_liste)}


def undo(db) -> dict:
    n = db.query(MediaGrant).filter(MediaGrant.granted_via == VIA).delete(synchronize_session=False)
    db.commit()
    return {"modus": "undo", "entfernt": n}


def main(argv: Optional[List[str]] = None, session_factory=None, out=sys.stdout) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--csv")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--undo", action="store_true")
    a = p.parse_args(argv)
    if session_factory is None:
        with contextlib.redirect_stdout(sys.stderr):
            from database import SessionLocal as session_factory  # noqa: N813
    db = session_factory()
    try:
        if a.undo:
            res = undo(db)
        else:
            if not a.csv:
                p.error("--csv is required (or --undo)")
            with open(a.csv, newline="", encoding="utf-8") as f:
                res = plan(db, list(csv.DictReader(f)), apply=a.apply)
    finally:
        db.close()
    out.write(json.dumps(res, ensure_ascii=False, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
