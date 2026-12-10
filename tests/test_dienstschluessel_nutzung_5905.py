"""#5905: a service key used with X-On-Behalf-Of counts as used, and the log
names it by fingerprint, not by a piece of its value, and the person by id,
not by e-mail.

Before, resolve_on_behalf_of never touched last_used_at (all seven portal-dienst
keys on the customer boxes read None while the cloud-api used them) and logged
the first 6 characters of the key plus the person's address at WARNING.
Real REST path with the portal-dienst key of #4821.
"""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import TenantAPIKey  # noqa: E402
from storage.service_keys import fingerprint  # noqa: E402
from tests.test_portal_dienst_4821 import OBO, PERSON, PORTAL, _ensure, env  # noqa: E402,F401


def _last_used(S):
    s = S()
    try:
        return s.query(TenantAPIKey).filter(TenantAPIKey.api_key == PORTAL).one().last_used_at
    finally:
        s.close()


def test_on_behalf_request_marks_the_key_used(env):
    c, S = env
    assert _last_used(S) is None
    _ensure(c)  # principals/ensure creates the person; it runs on behalf of her too
    r = c.get("/storage/list", headers=OBO, params={"limit": 1})
    assert r.status_code == 200, r.text
    assert _last_used(S) is not None


def test_log_names_fingerprint_and_user_id_only(env, caplog):
    c, S = env
    _ensure(c)
    with caplog.at_level(logging.DEBUG):
        r = c.get("/storage/list", headers=OBO, params={"limit": 1})
    assert r.status_code == 200, r.text
    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert f"fp={fingerprint(PORTAL)}" in text
    assert PERSON not in text
    assert PORTAL[:6] not in text
    on_behalf = [rec for rec in caplog.records if "on-behalf-of" in rec.getMessage()]
    assert on_behalf and all(rec.levelno <= logging.INFO for rec in on_behalf)


def test_refused_key_is_not_marked_used(env):
    """A key without is_service gets 403 and stays unused."""
    c, S = env
    s = S()
    s.add(TenantAPIKey(api_key="k-plain-5905", tenant_id="arkturian", label="plain", is_active=True))
    s.commit()
    s.close()
    r = c.get("/storage/list", headers={"X-API-KEY": "k-plain-5905", "X-On-Behalf-Of": PERSON})
    assert r.status_code == 403
    s = S()
    try:
        assert s.query(TenantAPIKey).filter(TenantAPIKey.api_key == "k-plain-5905").one().last_used_at is None
    finally:
        s.close()
