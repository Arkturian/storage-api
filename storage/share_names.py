"""#7368: a share link only works with the name it was handed out with.

On the share host (files.<instance>) a link reads <host>/<id>/<name>. Until
2026-12-17 nginx dropped the name and the bare id was enough, so public
objects could be found by counting. The share host now enters through
/storage/f/<id>/<name> (main.py), which passes only when the name is the one
share_url names (url_builder.share_name: the readable file name, else 12
characters of the checksum) or one the object had before. The bare id never
passes.

Earlier names: whenever original_filename or checksum changes the share
name, the previous one is kept in metadata_json["freigabe_namen"] (newest
last, at most MAX_EARLIER), so links that went out before keep working.
Changes before this module existed are not known. The key is server-owned:
a PATCH of metadata_json, also with null, neither sets nor clears it
(keep_server_keys), and no answer shows it (StorageObjectResponse).
"""
from typing import Iterable, List, Optional

from sqlalchemy import event, inspect
from sqlalchemy.orm.base import NEVER_SET, NO_VALUE

from models import FREIGABE_NAMEN_KEY as KEY
from models import StorageObject
from storage.url_builder import share_name

MAX_EARLIER = 10
_UNSET = (NO_VALUE, NEVER_SET)


def _new(target, oldvalue) -> bool:
    return oldvalue in _UNSET or not inspect(target).has_identity  # nothing went out yet


def earlier(obj) -> List[str]:
    md = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
    names = md.get(KEY)
    return [n for n in names if isinstance(n, str) and n] if isinstance(names, list) else []


def name_matches(obj, name: Optional[str]) -> bool:
    """True when `name` is the object's current share name or an earlier one.
    No name (the bare id) never matches."""
    if not name:
        return False
    return name == share_name(obj.original_filename, obj.checksum) or name in earlier(obj)


def keep_server_keys(old_md: Optional[dict], new_md: Optional[dict]) -> Optional[dict]:
    """The metadata_json a PATCH writes, with the server-owned earlier names
    taken from the stored object: a caller can neither forge nor wipe them,
    also not by resetting metadata_json to null."""
    old = old_md.get(KEY) if isinstance(old_md, dict) else None
    if not isinstance(new_md, dict):
        return {KEY: old} if old else new_md
    out = {k: v for k, v in new_md.items() if k != KEY}
    if old:
        out[KEY] = old
    return out


def _remember(names: Iterable[str], old: str) -> List[str]:
    kept = [n for n in names if n != old]
    kept.append(old)
    return kept[-MAX_EARLIER:]


def _keep(target, old: str, new: str) -> None:
    if not old or old == new:
        return  # nothing went out under an empty name
    md = dict(target.metadata_json) if isinstance(target.metadata_json, dict) else {}
    md[KEY] = _remember(earlier(target), old)
    target.metadata_json = md


@event.listens_for(StorageObject.original_filename, "set", active_history=True)
def _on_rename(target, value, oldvalue, initiator):
    if _new(target, oldvalue):
        return
    _keep(target, share_name(oldvalue, target.checksum), share_name(value, target.checksum))


@event.listens_for(StorageObject.checksum, "set", active_history=True)
def _on_new_bytes(target, value, oldvalue, initiator):
    if _new(target, oldvalue):
        return
    _keep(target, share_name(target.original_filename, oldvalue), share_name(target.original_filename, value))
