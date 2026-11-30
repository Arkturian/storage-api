"""Which key may sign, bind and publish which scope (6689/I2, 6725/I2).

Three rules live here, so /storage/sign, the grant routes and
scripts/service_keys.py read the same answer:

* **Sign-scope grammar.** ``tenant_api_keys.sign_scopes`` is a comma list.
  An entry is an exact scope (``project-api:canvas``) or a whole kind
  (``chat:*``). Every other wildcard form matches nothing, so a mistyped
  restriction fails closed.
* **Reserved kinds.** ``chat:`` (6689/I2) and ``aufgabe:`` (6725/I2) belong
  to one route profile each. Only a key with that profile may sign or manage bindings there;
  every other key gets 403 ``scope_reserved``, also a key whose
  ``sign_scopes`` is not narrowed at all (cloud-api, comm-api).
* **The publish step.** A service that has checked a person's or an agent's
  identity binds that one's *own* file to exactly one target scope. Which
  target kinds a key may publish to is listed on the key
  (``publish_families``); which source scopes count as "own" is fixed per
  target kind below.
"""
from __future__ import annotations

import re
from typing import FrozenSet, Iterable, Optional

from storage import route_profiles

_KIND_WILDCARD_RE = re.compile(r"^([a-z][a-z0-9-]{0,40}):\*$")

_AGENT_SOURCES = ("cloud-session:", "cloud-session-x:")
_PERSON_OR_AGENT_SOURCES = _AGENT_SOURCES + ("cloud-user:",)

# Target kind -> the scopes a file may be published from. content-post keeps
# the #3319 rule (agents only); chats and tasks also take a person's own files.
PUBLISH_SOURCES = {
    "content-post": _AGENT_SOURCES,
    "chat": _PERSON_OR_AGENT_SOURCES,
    "aufgabe": _PERSON_OR_AGENT_SOURCES,
}

# Kind -> the only route profile that may sign or manage bindings of it.
RESERVED_KINDS = {
    "chat": route_profiles.CHAT_SIGNER,
    "aufgabe": route_profiles.PROJECT_UPLOADER,
}


def scope_kind(scope: str) -> str:
    """'chat:42' -> 'chat'. Unlike the share family it keeps the full kind."""
    return scope.split(":", 1)[0]


def parse_sign_scopes(raw: Optional[str]) -> Optional[FrozenSet[str]]:
    """Entries of a key's sign_scopes, or None when the key is not narrowed.

    Only NULL means "not narrowed". A blank or comma-only value narrows to
    nothing (review Post 5764)."""
    if raw is None:
        return None
    return frozenset(s.strip() for s in str(raw).split(",") if s.strip())


def wildcard_kind(entry: str) -> Optional[str]:
    """'chat:*' -> 'chat'; None for an exact scope or a malformed wildcard."""
    m = _KIND_WILDCARD_RE.match(entry)
    return m.group(1) if m else None


def sign_scope_matches(scope: str, entries: Iterable[str]) -> bool:
    """Does one of the key's sign_scopes entries cover this scope?"""
    kind = scope_kind(scope)
    for entry in entries:
        if entry == scope:
            return True
        if wildcard_kind(entry) == kind:
            return True
    return False


def reserved_owner(scope: str) -> Optional[str]:
    return RESERVED_KINDS.get(scope_kind(scope))


def is_reserved(scope: str) -> bool:
    return reserved_owner(scope) is not None


def key_may_use(row, scope: str) -> bool:
    """False when the scope's kind is reserved for a profile this key lacks."""
    owner = reserved_owner(scope)
    return owner is None or (row is not None and getattr(row, "route_profile", None) == owner)


def publish_families(row) -> FrozenSet[str]:
    raw = getattr(row, "publish_families", None) if row is not None else None
    return frozenset(s.strip() for s in str(raw or "").split(",") if s.strip())


def publish_source_ok(src: str, target: str) -> bool:
    """Is `src` a scope a file may be published from to this target's kind?"""
    sources = PUBLISH_SOURCES.get(scope_kind(target))
    return bool(sources) and src.startswith(sources)


def is_publish_grant(row, scope: str, granted_via: str) -> bool:
    """Was this binding of `scope` made by the publish step for a kind this key
    publishes to? Inside a reserved kind only the publish step of the owning
    key binds a foreign file, so a share-ro: from a person or agent is one."""
    if scope_kind(scope) not in publish_families(row):
        return False
    via = granted_via or ""
    prefix = "share-ro:"
    return via.startswith(prefix) and publish_source_ok(via[len(prefix):], scope)


def is_publish(row, src: str, dsts) -> bool:
    """The publish step: exactly one target whose kind the key lists, from an allowed source."""
    return (len(dsts) == 1
            and scope_kind(dsts[0]) in publish_families(row)
            and publish_source_ok(src, dsts[0]))
