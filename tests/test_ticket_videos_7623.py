"""#7623: a video uploaded by ticket or in chunks gets its stream like one from /upload.

Both ways asked for derived data only when an analysis was wanted. With
ai_mode "none", the default, a video stayed without HLS and said nothing.
Everything else with "none" must stay untouched, the check status included.
"""
import base64
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hls_lokal_7000 import _laufen, _obj, _video, lokal, pytestmark  # noqa: E402,F401
from test_referenz_hls_7281_i7 import KUNDE, env  # noqa: E402,F401

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def _ticket(e, daten, name, **params):
    r = e["c"].post("/storage/upload-ticket", headers={"X-API-KEY": KUNDE},
                    params={"filename": name, "private": "true", **params})
    assert r.status_code == 200, r.text
    return e["c"].put(f"/storage/upload-ticket/{r.json()['token']}", content=daten)


def _stueckweise(e, daten, name, **params):
    b64 = base64.b64encode(daten).decode()
    q = {"upload_id": uuid.uuid4().hex, "total_chunks": 2, "filename": name, "private": "true", **params}
    h = {"X-API-KEY": KUNDE}
    mitte = len(b64) // 2
    assert e["c"].post("/storage/upload-chunk", params={**q, "index": 0}, content=b64[:mitte], headers=h).status_code == 200
    return e["c"].post("/storage/upload-chunk", params={**q, "index": 1}, content=b64[mitte:], headers=h)


WEGE = pytest.mark.parametrize("weg", [_ticket, _stueckweise])


@WEGE
def test_video_without_analysis_gets_a_stream(lokal, tmp_path, weg):
    r = weg(lokal, _video(tmp_path / "q.mp4", 320, 240, sekunden=1), "film.mp4")
    assert r.status_code == 200, r.text
    oid = r.json()["id"]
    assert len(lokal["queued"]) == 1 and _obj(lokal, oid).transcoding_status == "queued"
    assert _laufen(lokal, oid)["success"] is True
    o = _obj(lokal, oid)
    assert o.transcoding_status == "completed" and o.hls_url
    assert o.ai_safety_status != "pending"      # no analysis was asked for


@WEGE
@pytest.mark.parametrize("name,daten", [("bild.png", PNG), ("notiz.md", b"# Titel\n\nText\n")])
def test_other_types_without_analysis_stay_untouched(lokal, monkeypatch, weg, name, daten):
    import storage.service as svc
    gerufen = []

    async def _merken(obj, **kw):
        gerufen.append(kw)
    monkeypatch.setattr(svc, "enqueue_ai_safety_and_transcoding", _merken)
    r = weg(lokal, daten, name)
    assert r.status_code == 200, r.text
    assert gerufen == [] and lokal["queued"] == []


@WEGE
def test_failing_queue_never_fails_the_upload(lokal, monkeypatch, tmp_path, weg):
    import storage.service as svc

    async def _kaputt(*a, **kw):
        raise RuntimeError("queue down")
    monkeypatch.setattr(svc, "enqueue_ai_safety_and_transcoding", _kaputt)
    r = weg(lokal, _video(tmp_path / "q.mp4", 320, 240, sekunden=1), "film.mp4")
    assert r.status_code == 200 and _obj(lokal, r.json()["id"]) is not None


@WEGE
def test_encrypted_video_is_never_queued(lokal, monkeypatch, tmp_path, weg):
    import secrets
    monkeypatch.setenv("STORAGE_ENCRYPTION_BACKEND", "test")
    monkeypatch.setenv("STORAGE_ENCRYPTION_ALLOW_TEST_BACKEND", "1")
    monkeypatch.setenv("STORAGE_ENCRYPTION_TEST_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    from storage import encryption
    _, pub = encryption.generate_recovery_keypair()
    monkeypatch.setenv("STORAGE_ENCRYPTION_RECOVERY_PUBKEY", base64.b64encode(pub).decode())
    daten = _video(tmp_path / "q.mp4", 320, 240, sekunden=1)
    original = lokal["c"].post

    def post(url, **kw):   # an encrypted upload carries its name in a header only
        kw["params"].pop("filename", None)
        kw["params"]["encrypted"] = "true"
        kw["headers"] = {**kw["headers"], "X-Filename": "film.mp4"}
        return original(url, **kw)
    monkeypatch.setattr(lokal["c"], "post", post)
    r = weg(lokal, daten, "film.mp4")
    assert r.status_code == 200, r.text
    assert r.json()["encrypted"] is True and lokal["queued"] == []


def test_upload_stream_still_derives_nothing(lokal, tmp_path):
    daten = _video(tmp_path / "q.mp4", 320, 240, sekunden=1)
    r = lokal["c"].put("/storage/upload-stream", headers={"X-API-KEY": KUNDE}, params={"filename": "film.mp4"}, content=daten)
    assert r.status_code == 200, r.text
    assert lokal["queued"] == [] and _obj(lokal, r.json()["id"]).transcoding_status is None
