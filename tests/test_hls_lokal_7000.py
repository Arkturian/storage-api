"""#7000: videos on an instance without transcoding-api get a stream from the
"lokal" mode, and an instance without any transcoding says so on the object.
Real REST path and the real worker task, real ffmpeg; only the queue is a list.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import StorageObject  # noqa: E402
from test_referenz_hls_7281_i7 import KUNDE, env  # noqa: E402,F401

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="ffmpeg missing")


def _video(pfad, breite=1280, hoehe=720, sekunden=3, ton=True, farbe=True):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={breite}x{hoehe}:r=25:d={sekunden}"]
    if ton:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={sekunden}", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if farbe:
        # ffmpeg 9 takes primaries and transfer from the frames, older versions from the options (#7418)
        cmd += ["-vf", "setparams=color_primaries=bt709:color_trc=iec61966-2-1:colorspace=smpte170m"]
        cmd += ["-color_primaries", "bt709", "-color_trc", "iec61966-2-1", "-colorspace", "smpte170m"]
    subprocess.run(cmd + [str(pfad)], check=True)
    return Path(pfad).read_bytes()


def _probe(pfad, felder):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", f"stream={felder}",
                        "-of", "default=nw=1", str(pfad)], capture_output=True, text=True, check=True)
    return dict(z.split("=", 1) for z in r.stdout.split())


@pytest.fixture
def lokal(env):  # noqa: F811
    from config import settings
    from storage import transcoding_helper as T
    env["mp"].setattr(settings, "TRANSCODING_MODE", "lokal")
    env["mp"].setattr(settings, "TRANSCODING_MAX_SEKUNDEN", 3600, raising=False)
    # the fixture forces "enabled"; here the real decision counts
    # (the commit before #7000 has no grund_aus: there the cases fail on behaviour, not here)
    grund = getattr(T.TranscodingHelper, "grund_aus", lambda: "no reason known before #7000")
    env["mp"].setattr(T.TranscodingHelper, "is_enabled", staticmethod(lambda: grund() is None))
    return env


def _hochladen(e, daten, name="film.mp4"):
    r = e["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE},
                    files={"file": (name, daten, "video/mp4")},
                    data={"is_public": "false", "ai_mode": "none", "reuse_existing": "false"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _obj(e, oid):
    s = e["S"]()
    try:
        return s.get(StorageObject, oid)
    finally:
        s.close()


def _laufen(e, oid):
    assert e["queued"] and e["queued"][-1][0] == (oid,), e["queued"]
    return e["T"]._process_video_transcoding_impl(oid, **e["queued"][-1][1])


def test_upload_gets_a_stream_with_its_colours(lokal, tmp_path):
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4"))
    assert _obj(lokal, oid).transcoding_status == "queued"
    assert _laufen(lokal, oid)["success"] is True
    o = _obj(lokal, oid)
    assert (o.transcoding_status, o.transcoding_error) == ("completed", None)
    from storage.transcoding_helper import hls_output_dir
    ordner = hls_output_dir(o)
    assert o.hls_url.endswith(f"/{ordner.name}/master.m3u8")
    master = (ordner / "master.m3u8").read_text()
    assert "RESOLUTION=1280x720" in master and "RESOLUTION=854x480" in master and "1080p" not in master
    seg = ordner / "720p_000.ts"
    assert _probe(seg, "color_primaries,color_transfer,color_space") == {
        "color_primaries": "bt709", "color_transfer": "iec61966-2-1", "color_space": "smpte170m"}
    assert not [p for p in ordner.parent.iterdir() if p.name.startswith((".tmp-", ".alt-"))]


@pytest.mark.parametrize("breite,hoehe,erwartet", [(720, 1280, ["720x1280", "480x854"]), (320, 240, ["320x240"])])
def test_portrait_and_small_sources(lokal, tmp_path, breite, hoehe, erwartet):
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", breite, hoehe, ton=False, farbe=False))
    assert _laufen(lokal, oid)["success"] is True
    from storage.transcoding_helper import hls_output_dir
    master = (hls_output_dir(_obj(lokal, oid)) / "master.m3u8").read_text()
    assert [z.split("RESOLUTION=")[1] for z in master.splitlines() if "RESOLUTION=" in z] == erwartet


def test_too_long_fails_with_a_reason_and_keeps_the_old_stream(lokal, tmp_path):
    from config import settings
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=2))
    assert _laufen(lokal, oid)["success"] is True
    from storage.transcoding_helper import hls_output_dir
    vorher = (hls_output_dir(_obj(lokal, oid)) / "master.m3u8").read_text()
    lokal["mp"].setattr(settings, "TRANSCODING_MAX_SEKUNDEN", 1, raising=False)
    assert _laufen(lokal, oid)["success"] is False
    o = _obj(lokal, oid)
    assert o.transcoding_status == "failed" and "at most 1 s" in o.transcoding_error
    assert (hls_output_dir(o) / "master.m3u8").read_text() == vorher


def test_broken_video_fails_with_a_reason(lokal, tmp_path):
    oid = _hochladen(lokal, b"\x00\x00\x00\x18ftypmp42" + b"x" * 500)
    _laufen(lokal, oid)
    o = _obj(lokal, oid)
    assert o.transcoding_status == "failed" and o.transcoding_error and not o.hls_url


@pytest.mark.parametrize("modus,teil", [("disabled", "switched off"), ("", "switched off")])
def test_switched_off_says_so(lokal, tmp_path, modus, teil):
    from config import settings
    lokal["mp"].setattr(settings, "TRANSCODING_MODE", modus)
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    o = _obj(lokal, oid)
    assert lokal["queued"] == [] and o.transcoding_status == "nicht_eingerichtet" and teil in o.transcoding_error


def test_missing_ffmpeg_says_so(lokal, tmp_path):
    from storage import hls_lokal
    lokal["mp"].setattr(hls_lokal.shutil, "which", lambda prog: None if prog == "ffmpeg" else "/usr/bin/x")
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    o = _obj(lokal, oid)
    assert lokal["queued"] == [] and o.transcoding_status == "nicht_eingerichtet"
    assert "ffmpeg is not installed" in o.transcoding_error


def test_queue_down_keeps_the_upload_and_says_so(lokal, tmp_path):
    import celery_app

    def kaputt(*a, **k):
        raise ConnectionError("redis gone")

    lokal["mp"].setattr(celery_app.app, "send_task", kaputt)
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    o = _obj(lokal, oid)
    assert o.transcoding_status == "nicht_eingerichtet" and "queue not reachable" in o.transcoding_error


def test_backlog_script_counts_and_queues(lokal, tmp_path):
    from config import settings
    lokal["mp"].setattr(settings, "TRANSCODING_MODE", "disabled")
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import hls_nachholen
    assert hls_nachholen.main(["--apply"]) == 2  # still off: refused
    lokal["mp"].setattr(settings, "TRANSCODING_MODE", "lokal")
    assert hls_nachholen.main([]) == 0 and lokal["queued"] == []  # count only
    assert hls_nachholen.main(["--apply"]) == 0
    assert lokal["queued"][-1][0] == (oid,) and _obj(lokal, oid).transcoding_status == "queued"


def test_task_modules_from_the_environment(monkeypatch):
    import importlib
    pytest.importorskip("celery")
    import celery_app
    monkeypatch.setenv("CELERY_TASK_MODULES", "tasks.transcoding")
    try:
        assert list(importlib.reload(celery_app).app.conf.include) == ["tasks.transcoding"]
    finally:
        monkeypatch.delenv("CELERY_TASK_MODULES")
        importlib.reload(celery_app)


@pytest.fixture
def ohne_ki(lokal):
    from config import settings
    lokal["mp"].setattr(settings, "STORAGE_KI_ARBEITER", False, raising=False)
    return lokal


def _bild():
    import base64
    return base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def test_without_ai_worker_explicit_analysis_is_refused_before_storing(ohne_ki):
    s = ohne_ki["S"]()
    vorher = s.query(StorageObject).count()
    s.close()
    r = ohne_ki["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE}, files={"file": ("b.png", _bild(), "image/png")},
                          data={"is_public": "true", "ai_mode": "safety", "reuse_existing": "false"})
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "ki_nicht_eingerichtet"), r.text
    s = ohne_ki["S"]()
    assert s.query(StorageObject).count() == vorher
    s.close()


def test_without_ai_worker_publishing_queues_nothing_and_blocks_nothing(ohne_ki, monkeypatch):
    """Going public asks for a check on its own; with nobody to run it the image
    must not wait for good (it stayed 451 'pending' before)."""
    import types
    from types import SimpleNamespace
    calls = []
    fake = types.ModuleType("tasks.ai_analysis")
    for name in ("process_safety_check_only", "process_vision_analysis_only", "process_image_analysis",
                 "process_video_analysis", "process_text_analysis"):
        setattr(fake, name, SimpleNamespace(delay=lambda *a, _n=name: calls.append(_n)))
    monkeypatch.setitem(sys.modules, "tasks.ai_analysis", fake)
    r = ohne_ki["c"].post("/storage/upload", headers={"X-API-KEY": KUNDE}, files={"file": ("b.png", _bild(), "image/png")},
                          data={"is_public": "false", "ai_mode": "none", "reuse_existing": "false"})
    oid = r.json()["id"]
    assert ohne_ki["c"].patch(f"/storage/objects/{oid}", headers={"X-API-KEY": KUNDE},
                              json={"is_public": True}).status_code == 200
    assert calls == [] and _obj(ohne_ki, oid).ai_safety_status != "pending"


def test_health_says_whether_ai_tasks_are_queued(lokal):
    from config import settings
    assert lokal["c"].get("/health").json()["ki_arbeiter"] is True
    lokal["mp"].setattr(settings, "STORAGE_KI_ARBEITER", False, raising=False)
    assert lokal["c"].get("/health").json()["ki_arbeiter"] is False


def test_time_limit_is_named(lokal, tmp_path):
    from storage import transcoding_helper as T

    class SoftTimeLimitExceeded(Exception):
        pass

    def zu_lang(*a, **k):
        raise SoftTimeLimitExceeded()

    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    lokal["mp"].setattr(T.TranscodingHelper, "transcode_video_sync", staticmethod(zu_lang))
    _laufen(lokal, oid)
    assert "time limit (55 min)" in _obj(lokal, oid).transcoding_error


def test_time_limit_during_ffmpeg_stops_the_run_for_good(lokal, tmp_path):
    """#7000 M2: the soft limit arrives while ffmpeg runs. Nothing may finish
    later: no stream swapped in, no "completed" after "failed"."""
    import signal
    import time

    class SoftTimeLimitExceeded(Exception):
        pass

    def ausloesen(*_):
        raise SoftTimeLimitExceeded()

    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", 1920, 1080, sekunden=20))
    from storage.transcoding_helper import hls_output_dir
    ordner = hls_output_dir(_obj(lokal, oid))
    alt = signal.signal(signal.SIGALRM, ausloesen)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        lokal["T"]._process_video_transcoding_impl(oid, **lokal["queued"][-1][1])
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, alt)
    time.sleep(3)
    o = _obj(lokal, oid)
    assert o.transcoding_status == "failed" and "time limit" in o.transcoding_error and not o.hls_url
    assert not (ordner / "master.m3u8").exists()
    assert not [p for p in ordner.parent.iterdir() if p.name.startswith((".tmp-", ".alt-"))]
    laeuft = subprocess.run(["pgrep", "-f", str(ordner.parent)], capture_output=True, text=True).stdout.strip()
    assert laeuft == "", "ffmpeg still running"


def test_refused_attempt_overwrites_nothing_newer(lokal, tmp_path):
    from storage import transcoding_helper as T
    oid = _hochladen(lokal, _video(tmp_path / "q.mp4", sekunden=1))
    T._vermerken(oid, "an older attempt", "transcoding queue not reachable: X")
    assert _obj(lokal, oid).transcoding_status == "queued"


def test_switch_value_must_be_an_or_aus(monkeypatch):
    import config
    for wert, soll in (("an", True), ("aus", False), ("", False), ("1", True)):
        monkeypatch.setenv("STORAGE_KI_TEST", wert)
        assert config._schalter("STORAGE_KI_TEST", "aus") is soll
    monkeypatch.setenv("STORAGE_KI_TEST", "on ")
    with pytest.raises(ValueError):
        config._schalter("STORAGE_KI_TEST", "aus")
