"""#7368: a share link only works with the name it was handed out with.

On the share host (files.<instance>) a link reads <host>/<id>/<name>. Until
2026-12-17 nginx dropped the name and the bare id was enough, so public
objects could be found by counting. The share host now enters through
/storage/f/<id>[/<name>] (main.py), which passes only when the name is the
one share_url names, or one the object had before.

Earlier names: whenever original_filename changes, the previous share name is
kept in metadata_json["freigabe_namen"] (newest last, at most MAX_EARLIER),
so links that went out before a rename keep working. Renames before this
module existed are not known. The key is server-owned: a PATCH of
metadata_json neither sets nor clears it (keep_server_keys).
"""
from typing import Iterable, List, Optional

from sqlalchemy import event
from sqlalchemy.orm.base import NEVER_SET, NO_VALUE

from models import StorageObject
from storage.url_builder import _share_name

KEY = "freigabe_namen"
MAX_EARLIER = 10


def earlier(obj) -> List[str]:
    md = obj.metadata_json if isinstance(obj.metadata_json, dict) else {}
    names = md.get(KEY)
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []


def name_matches(obj, name: Optional[str]) -> bool:
    """True when `name` (None or "" for a bare id) is the object's current
    share name or an earlier one. A bare id only matches when share_url
    itself has no name (nothing readable left of the file name)."""
    asked = name or ""
    return asked == _share_name(obj.original_filename) or asked in earlier(obj)


def keep_server_keys(old_md: Optional[dict], new_md: Optional[dict]) -> Optional[dict]:
    """The metadata_json a PATCH writes, with the server-owned earlier names
    taken from the stored object (a caller can neither forge nor wipe them)."""
    if not isinstance(new_md, dict):
        return new_md
    out = {k: v for k, v in new_md.items() if k != KEY}
    old = (old_md or {}).get(KEY) if isinstance(old_md, dict) else None
    if old:
        out[KEY] = old
    return out


def _remember(names: Iterable[str], old: str) -> List[str]:
    kept = [n for n in names if n != old]
    kept.append(old)
    return kept[-MAX_EARLIER:]


@event.listens_for(StorageObject.original_filename, "set", active_history=True)
def _on_rename(target, value, oldvalue, initiator):
    if oldvalue in (None, NO_VALUE, NEVER_SET):
        return  # a new object, nothing went out under an earlier name
    old, new = _share_name(oldvalue), _share_name(value)
    if old == new:
        return
    md = dict(target.metadata_json) if isinstance(target.metadata_json, dict) else {}
    md[KEY] = _remember(earlier(target), old)
    target.metadata_json = md
