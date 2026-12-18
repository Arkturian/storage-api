"""#7000, cerne 17.12.2026: the video worker gave up on every task with
"No module named 'models'" (unit without PYTHONPATH), and the objects stayed
"queued" for good, out of reach of the backlog run. Now the given-up task
says why on the object, a set-up fault is queued again by the hourly backlog
run, and stuck attempts can be taken along by hand.
Real REST upload and the real task wrapper; only the queue is a list.
"""
import importlib
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from models import StorageObject  # noqa: E402
from test_hls_lokal_7000 import _hochladen, _obj, _video, lokal, pytestmark  # noqa: E402,F401
from test_referenz_hls_7281_i7 import env  # noqa: E402,F401


class _Versuch:
    """What Celery hands a bound task: the attempt number and retry()."""

    def __init__(self, retries, max_retries=2):
        self.request = type("R", (), {"retries": retries})()
        self.max_retries = max_retries

    def retry(self, exc=None):
        raise _Wiederholt()


class _Wiederholt(Exception):
    pass


def _bricht_ab(e, T, fehler):
    def impl(*a, **k):
        raise fehler
    e["mp"].setattr(T, "_process_video_transcoding_impl", impl)


@pytest.fixture
def echte(lokal):
    """The task wrapper as written in tasks/transcoding.py (the env fixture
    swaps it for a list; with its stand-in app the decorator keeps the bare
    function)."""
    T = lokal["T"]
    liste = T.process_video_transcoding
    importlib.reload(T)
    f = T.process_video_transcoding
    lokal["mp"].setattr(T, "process_video_transcoding", liste)
    return T, f


def test_missing_module_on_the_last_attempt_says_so_and_comes_back(echte, lokal, tmp_path):
    T, f = echte
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    assert _obj(lokal, oid).transcoding_status == "queued"
    _bricht_ab(lokal, T, ModuleNotFoundError("No module named 'models'"))
    with pytest.raises(ModuleNotFoundError):
        f(_Versuch(retries=2), oid)
    o = _obj(lokal, oid)
    assert o.transcoding_status == "nicht_eingerichtet"
    assert "not set up" in o.transcoding_error and "No module named 'models'" in o.transcoding_error
    # the hourly backlog run queues it again by itself
    import hls_nachholen
    vorher = len(lokal["queued"])
    assert hls_nachholen.main(["--apply"]) == 0
    assert len(lokal["queued"]) == vorher + 1 and lokal["queued"][-1][0] == (oid,)
    assert _obj(lokal, oid).transcoding_status == "queued"


def test_before_the_last_attempt_it_retries_and_stays_queued(echte, lokal, tmp_path):
    T, f = echte
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    _bricht_ab(lokal, T, ModuleNotFoundError("No module named 'models'"))
    with pytest.raises(_Wiederholt):
        f(_Versuch(retries=1), oid)
    assert _obj(lokal, oid).transcoding_status == "queued"


def test_other_error_on_the_last_attempt_fails_and_is_not_queued_again(echte, lokal, tmp_path):
    T, f = echte
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    _bricht_ab(lokal, T, OSError("disk full"))
    with pytest.raises(OSError):
        f(_Versuch(retries=2), oid)
    o = _obj(lokal, oid)
    assert o.transcoding_status == "failed" and "gave up" in o.transcoding_error and "disk full" in o.transcoding_error
    import hls_nachholen
    vorher = len(lokal["queued"])
    assert hls_nachholen.main(["--apply"]) == 0
    assert len(lokal["queued"]) == vorher


def test_finished_object_is_left_alone(echte, lokal, tmp_path):
    T, f = echte
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    s = lokal["S"]()
    s.get(StorageObject, oid).transcoding_status = "completed"
    s.commit()
    s.close()
    _bricht_ab(lokal, T, ModuleNotFoundError("No module named 'models'"))
    with pytest.raises(ModuleNotFoundError):
        f(_Versuch(retries=2), oid)
    assert _obj(lokal, oid).transcoding_status == "completed"


def _alt_machen(e, oid, stunden):
    s = e["S"]()
    o = s.get(StorageObject, oid)
    o.updated_at = datetime.utcnow() - timedelta(hours=stunden)
    s.commit()
    s.close()


def test_stuck_attempts_only_by_hand_and_only_when_old(lokal, tmp_path):
    import hls_nachholen
    alt = _hochladen(lokal, _video(tmp_path / "a.mp4", sekunden=1))
    frisch = _hochladen(lokal, _video(tmp_path / "b.mp4", sekunden=1))
    _alt_machen(lokal, alt, 3)
    vorher = len(lokal["queued"])
    assert hls_nachholen.main(["--apply"]) == 0
    assert len(lokal["queued"]) == vorher  # not on its own
    with pytest.raises(SystemExit):
        hls_nachholen.main(["--haengend-stunden", "1", "--apply"])  # below the task's limit
    assert hls_nachholen.main(["--haengend-stunden", "2", "--apply"]) == 0
    neu = [q[0] for q in lokal["queued"][vorher:]]
    assert neu == [(alt,)], neu
    assert frisch not in [q[0][0] for q in lokal["queued"][vorher:]]
    # queuing changes the row (new transcoding_queued_at): a second run right after takes nothing
    danach = len(lokal["queued"])
    assert hls_nachholen.main(["--haengend-stunden", "2", "--apply"]) == 0
    assert len(lokal["queued"]) == danach


def test_a_new_attempt_on_a_processing_row_is_not_stuck(lokal, tmp_path):
    """#7000 H1: a redelivered attempt (worker restarted mid-run, task_acks_late)
    finds the row already "processing"/0 from hours ago. While it runs, the
    by-hand stuck run must not take the video again."""
    import hls_nachholen
    from storage import transcoding_helper
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    s = lokal["S"]()
    o = s.get(StorageObject, oid)
    o.transcoding_status, o.transcoding_progress = "processing", 0
    s.commit()
    s.close()
    _alt_machen(lokal, oid, 3)
    gesehen = []

    def waehrend(*a, **k):
        db = lokal["S"]()
        try:
            gesehen.append([x.id for x in hls_nachholen.kandidaten(db, haengend_stunden=2)])
        finally:
            db.close()
        return True

    lokal["mp"].setattr(transcoding_helper.TranscodingHelper, "transcode_video_sync", staticmethod(waehrend))
    lokal["T"]._process_video_transcoding_impl(oid, **lokal["queued"][-1][1])
    assert gesehen == [[]], gesehen


def test_state_names_agree(echte):
    from storage import transcoding_helper
    assert echte[0].NICHT_EINGERICHTET == transcoding_helper.NICHT_EINGERICHTET


def test_a_task_for_a_video_replaced_without_stream_does_nothing(lokal, tmp_path):
    """#6934 M1: a task queued before PUT hls=false must not build the stream
    when it runs afterwards; the choice stays on the object."""
    from storage import transcoding_helper
    oid = _hochladen(lokal, _video(tmp_path / "o.mp4", sekunden=1))
    s = lokal["S"]()
    s.get(StorageObject, oid).transcoding_status = transcoding_helper.OHNE_STREAM
    s.commit()
    s.close()
    gerufen = []
    lokal["mp"].setattr(transcoding_helper.TranscodingHelper, "transcode_video_sync",
                        staticmethod(lambda *a, **k: gerufen.append(a) or True))
    ergebnis = lokal["T"]._process_video_transcoding_impl(oid, **lokal["queued"][-1][1])
    s = lokal["S"]()
    try:
        assert (gerufen, ergebnis["success"], s.get(StorageObject, oid).transcoding_status) == \
            ([], False, transcoding_helper.OHNE_STREAM)
    finally:
        s.close()
