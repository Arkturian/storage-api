"""#7063 review H2: cleanup_expired removes an expired row only when its file
went too. A failed file deletion keeps the row for the next run; a successful
one removes both. Real script function against a scratch database."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import models  # noqa: E402
from models import StorageObject  # noqa: E402


def _setup(tmp_path, monkeypatch, delete_result):
    from scripts import cleanup_expired as C
    eng = create_engine(f"sqlite:///{tmp_path/'c.db'}")
    models.Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    monkeypatch.setattr(C, "SessionLocal", S)
    calls = []

    def fake_delete(key, tenant):
        calls.append(key)
        return delete_result

    monkeypatch.setattr(C.generic_storage, "delete", fake_delete)
    monkeypatch.setattr(C, "_delete_embedding", lambda obj: None)
    s = S()
    s.add(StorageObject(object_key="enc_abc.bin", tenant_id="arkturian", is_public=False, mime_type="text/plain",
                        expires_at=datetime.utcnow() - timedelta(hours=1), metadata_json={}))
    s.commit()
    s.close()
    return C, S, calls


def _rows(S):
    s = S()
    try:
        return s.query(StorageObject).count()
    finally:
        s.close()


def test_failed_file_deletion_keeps_the_row(tmp_path, monkeypatch):
    C, S, calls = _setup(tmp_path, monkeypatch, False)
    assert C.cleanup_expired() == 0
    assert calls == ["enc_abc.bin"] and _rows(S) == 1


def test_successful_file_deletion_removes_the_row(tmp_path, monkeypatch):
    C, S, calls = _setup(tmp_path, monkeypatch, True)
    assert C.cleanup_expired() == 1
    assert calls == ["enc_abc.bin"] and _rows(S) == 0
