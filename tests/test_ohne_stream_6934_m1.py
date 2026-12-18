"""#6934 M1 (ReviewCodex, #7000 Kommentar 37090): a video replaced with
hls=false got its stream after all, from the backlog run of the Kundenlauf
(hls_nachholen --apply) or from PATCH is_public. The choice now stays on the
object until a replace without hls=false lifts it.

Real REST path, real test database, the real enqueue_transcoding; only the
hand-over to Celery is caught, through a stand-in `celery_app` module (the
test environment has no celery). The first test is ReviewCodex's probe
(test_rc_6934_kundenlauf.py), with only that import changed.
"""
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from test_austausch_ohne_stream_6934 import _obj, _put, _set, _upload, _video, env, queued  # noqa: E402,F401


def _celery_fangen(monkeypatch):
    calls = []
    stand_in = types.ModuleType("celery_app")
    stand_in.app = types.SimpleNamespace(send_task=lambda name, args, **kw: calls.append(args[0]))
    monkeypatch.setitem(sys.modules, "celery_app", stand_in)
    return calls


@pytest.fixture
def gesendet(monkeypatch):
    """Transcoding in mode "lokal", the Celery hand-over caught."""
    from config import settings
    calls = _celery_fangen(monkeypatch)
    monkeypatch.setattr(settings, "STORAGE_KI_ARBEITER", False)
    monkeypatch.setattr(settings, "TRANSCODING_MODE", "lokal")
    return calls


def _film(env, tmp_path, monkeypatch, status=None, public=True):  # noqa: F811
    from config import settings
    monkeypatch.setattr(settings, "TRANSCODING_MODE", "disabled")
    oid = _upload(env, data=_video(tmp_path, "red"), name="film.mp4", mime="video/mp4", public=public)["id"]
    _set(env, oid, mime_type="video/mp4", hls_url=None, transcoding_status=status)
    monkeypatch.setattr(settings, "TRANSCODING_MODE", "lokal")
    return oid


def _nachholen(env, monkeypatch):  # noqa: F811
    from scripts import hls_nachholen as h
    monkeypatch.setattr(getattr(h, "database", h), "SessionLocal", env.S)
    assert h.main(["--apply"]) == 0


@pytest.mark.parametrize("modus", [None, "nicht_eingerichtet"])
@pytest.mark.parametrize("ohne_stream", [True, False])
def test_kundenlauf(env, queued, monkeypatch, tmp_path, modus, ohne_stream):  # noqa: F811
    from config import settings
    from scripts import hls_nachholen as h
    gesendet = _celery_fangen(monkeypatch)
    monkeypatch.setattr(settings, 'STORAGE_KI_ARBEITER', False)
    monkeypatch.setattr(settings, 'TRANSCODING_MODE', 'disabled')
    oid = _upload(env, data=_video(tmp_path, 'red'), name='film.mp4', mime='video/mp4', public=True)['id']
    _set(env, oid, mime_type='video/mp4', hls_url=None, transcoding_status=modus)
    monkeypatch.setattr(settings, 'TRANSCODING_MODE', 'lokal')
    if ohne_stream:
        res = _put(env, oid, _video(tmp_path, 'blue'), hls='false')
        assert res.status_code == 200
    assert not gesendet
    monkeypatch.setattr(getattr(h, 'database', h), 'SessionLocal', env.S)
    assert h.main(['--apply']) == 0
    status = _obj(env, oid).transcoding_status
    if ohne_stream:
        assert (gesendet, status == 'queued') == ([], False)
    else:
        assert (gesendet, status) == ([oid], 'queued')


def test_the_choice_is_on_the_object(env, queued, gesendet, monkeypatch, tmp_path):  # noqa: F811
    oid = _film(env, tmp_path, monkeypatch)
    assert _put(env, oid, _video(tmp_path, "blue"), hls="false").status_code == 200
    obj = _obj(env, oid)
    assert (obj.transcoding_status, obj.hls_url, gesendet) == ("ohne_stream", None, [])


def test_patch_public_does_not_build_it(env, queued, gesendet, monkeypatch, tmp_path):  # noqa: F811
    oid = _film(env, tmp_path, monkeypatch, public=False)
    assert _put(env, oid, _video(tmp_path, "blue"), hls="false").status_code == 200
    r = env.c.patch(f"/storage/objects/{oid}", json={"is_public": True})
    assert r.status_code == 200, r.text
    assert gesendet == []
    assert _obj(env, oid).transcoding_status == "ohne_stream"


def test_a_default_replace_lifts_it(env, queued, gesendet, monkeypatch, tmp_path):  # noqa: F811
    oid = _film(env, tmp_path, monkeypatch)
    assert _put(env, oid, _video(tmp_path, "blue"), hls="false").status_code == 200
    assert _put(env, oid, _video(tmp_path, "green")).status_code == 200
    assert gesendet == [oid]
    assert _obj(env, oid).transcoding_status == "queued"


def test_lifted_then_refused_queue_is_caught_up_again(env, queued, gesendet, monkeypatch, tmp_path):  # noqa: F811
    from config import settings
    oid = _film(env, tmp_path, monkeypatch)
    assert _put(env, oid, _video(tmp_path, "blue"), hls="false").status_code == 200
    monkeypatch.setattr(settings, "TRANSCODING_MODE", "disabled")
    assert _put(env, oid, _video(tmp_path, "green")).status_code == 200
    assert _obj(env, oid).transcoding_status == "nicht_eingerichtet"
    monkeypatch.setattr(settings, "TRANSCODING_MODE", "lokal")
    _nachholen(env, monkeypatch)
    assert gesendet == [oid]


def test_a_second_hls_false_still_goes(env, queued, gesendet, monkeypatch, tmp_path):  # noqa: F811
    oid = _film(env, tmp_path, monkeypatch)
    assert _put(env, oid, _video(tmp_path, "blue"), hls="false").status_code == 200
    r = _put(env, oid, _video(tmp_path, "green"), hls="false")
    assert r.status_code == 200, r.text
    assert (gesendet, _obj(env, oid).transcoding_status) == ([], "ohne_stream")


def test_other_videos_are_still_caught_up(env, queued, gesendet, monkeypatch, tmp_path):  # noqa: F811
    ohne = _film(env, tmp_path, monkeypatch)
    assert _put(env, ohne, _video(tmp_path, "blue"), hls="false").status_code == 200
    andere = _film(env, tmp_path, monkeypatch)
    _nachholen(env, monkeypatch)
    assert gesendet == [andere]


@pytest.mark.parametrize("vorher", [None, "nicht_eingerichtet"])
def test_wahl_beim_ersten_commit(env, queued, gesendet, monkeypatch, tmp_path, vorher):  # noqa: F811
    """ReviewCodex round 2 (#7000/37217), taken over as written: a backlog run
    right after the new bytes are committed must already see the choice."""
    from storage import cache_files
    from scripts import hls_nachholen as h
    from models import StorageObject
    oid = _film(env, tmp_path, monkeypatch, status=vorher)
    alt = _obj(env, oid).checksum
    beobachtet = []
    monkeypatch.setattr(h.database, "SessionLocal", env.S)
    orig = cache_files.drop_derivatives

    def nachholen(obj):
        with env.S() as db:
            x = db.get(StorageObject, oid)
            beobachtet.append((x.checksum != alt, x.transcoding_status))
        assert h.main(["--apply"]) == 0
        return orig(obj)
    monkeypatch.setattr(cache_files, "drop_derivatives", nachholen)
    r = _put(env, oid, _video(tmp_path, "blue"), hls="false")
    assert r.status_code == 200, r.text
    assert (beobachtet, gesendet, _obj(env, oid).transcoding_status) == ([(True, "ohne_stream")], [], "ohne_stream")


@pytest.mark.parametrize("an", [True, False])
def test_queueing_checks_the_choice_again_when_it_writes(env, queued, gesendet, monkeypatch, tmp_path, an):  # noqa: F811
    """ReviewCodex #7000/37217: a replace with hls=false that commits between
    enqueue_transcoding's read and its write must win. Mode on: nothing is
    sent and the row is not overwritten with "queued"; mode off: the row is
    not overwritten with "nicht_eingerichtet" (the backlog would take it)."""
    import database
    from models import StorageObject
    from storage import transcoding_helper as T
    oid = _film(env, tmp_path, monkeypatch)
    monkeypatch.setattr(database, "SessionLocal", env.S)

    def dazwischen():
        with env.S() as db:
            db.get(StorageObject, oid).transcoding_status = T.OHNE_STREAM
            db.commit()
        return an
    monkeypatch.setattr(T.TranscodingHelper, "is_enabled", staticmethod(dazwischen))
    assert T.enqueue_transcoding(oid) is False
    assert (gesendet, _obj(env, oid).transcoding_status) == ([], "ohne_stream")
