"""#3413 (Cloud d9b2db23, 03.12.2026): the shadow visibility suggestion via Jev
is removed completely, not only switched off. Private stays the default; no
upload path asks Jev any more, whatever EINSTUFUNG_ENABLED says.
"""
import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_the_module_is_gone():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("storage.einstufung")


def test_no_upload_path_schedules_a_suggestion():
    src = (ROOT / "storage" / "routes.py").read_text(encoding="utf-8")
    assert "einstufung" not in src
    assert "schatten_bald" not in src
