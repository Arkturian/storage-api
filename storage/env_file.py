"""One variable in a systemd/dotenv style file, written atomically (#4359).

Used to hand a generated key to the service that needs it without the value
passing through a terminal, a log or a message. Other lines stay untouched.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_VALUE_RE = re.compile(r"[A-Za-z0-9._~+/=-]+")


def _line_name(line: str) -> Optional[str]:
    s = line.strip()
    if s.startswith("export "):
        s = s[len("export "):].lstrip()
    name, sep, _ = s.partition("=")
    return name.strip() if sep and _NAME_RE.fullmatch(name.strip()) else None


def _line_value(line: str) -> str:
    _, _, raw = line.strip().partition("=")
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    return raw


class EnvFile:
    """Reads and replaces ``NAME=value`` lines in one file.

    New files get mode 0600. An existing file keeps owner and group; its mode
    loses every bit for others and group write. Before a change the old file
    is copied to ``<file>.bak-<UTC>`` (0600), which ``restore`` puts back.
    """

    def __init__(self, path: Path, clock: Optional[Callable[[], datetime]] = None):
        self.path = Path(path)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def check_name(name: str) -> None:
        if not _NAME_RE.fullmatch(name or ""):
            raise ValueError("variable name must match [A-Z_][A-Z0-9_]*")

    def _lines(self) -> list:
        if not self.path.exists():
            return []
        return self.path.read_text().splitlines(keepends=True)

    def get(self, name: str) -> Optional[str]:
        self.check_name(name)
        value = None
        for line in self._lines():
            if _line_name(line) == name:
                value = _line_value(line)
        return value or None

    def set(self, name: str, value: str) -> Optional[Path]:
        """Write ``name=value``; returns the backup path (None for a new file)."""
        self.check_name(name)
        if not _VALUE_RE.fullmatch(value or ""):
            raise ValueError("value must be a plain token")
        lines = self._lines()
        out, done = [], False
        for line in lines:
            if _line_name(line) == name:
                if not done:
                    out.append(f"{name}={value}\n")
                    done = True
                continue
            out.append(line)
        if not done:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.append(f"{name}={value}\n")

        existed = self.path.exists()
        backup = None
        if existed:
            st = self.path.stat()
            mode = st.st_mode & 0o750
            backup = self.path.with_name(f"{self.path.name}.bak-{self._clock().strftime('%Y%m%dT%H%M%SZ')}")
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh, open(self.path, "rb") as src:
                shutil.copyfileobj(src, fh)
        else:
            mode = 0o600
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.writelines(out)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, mode)
            if existed and os.geteuid() == 0:
                os.chown(tmp, st.st_uid, st.st_gid)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return backup

    def restore(self, backup: Optional[Path]) -> None:
        """Undo ``set``: put the backup back, or remove a file ``set`` created."""
        if backup is None:
            self.path.unlink(missing_ok=True)
        else:
            os.replace(backup, self.path)
