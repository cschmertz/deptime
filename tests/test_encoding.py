"""What a pipe carries. On Windows, Python 3.12 to 3.14 give a pipe the system's code page (cp1252), which has no `→`;
PYTHONIOENCODING gives any system one."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests.test_upgrade import CODE

ERROR = "❌ failed\nImportError: cannot import name 'OldThing' from 'httpx'\n"


def _deptime(index_file, settings, *args: str, stdin: bytes = b"", **env: str) -> tuple[int, str]:
    keep = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    keep |= {
        "DEPTIME_INDEX_PATH": str(index_file),
        "DEPTIME_COVERAGE_FILE": str(settings.coverage_file),
        "DEPTIME_OFFLINE": "1",
    }
    out = subprocess.run(
        [sys.executable, "-m", "deptime.cli", *args], input=stdin, capture_output=True, env=keep | env
    )
    return out.returncode, out.stdout.decode("utf-8")


PIPES = pytest.mark.parametrize("env", [{}, {"PYTHONIOENCODING": "cp1252"}], ids=["system", "cp1252"])


@PIPES
def test_a_piped_report_is_utf_8(tmp_path, index_file, settings, env):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj/a.py").write_text(CODE)
    args = ("--package", "httpx", "--from", "0.27.2", "--to", "0.28.1", "--annotations")
    code, out = _deptime(index_file, settings, "check-upgrade", str(tmp_path / "proj"), *args, **env)
    assert code == 1
    assert "httpx 0.27.2 → 0.28.1" in out and "::error file=" in out


@PIPES
def test_a_piped_traceback_is_read_as_utf_8(index_file, settings, env):
    code, out = _deptime(index_file, settings, "explain", stdin=ERROR.encode(), **env)
    assert code == 0 and json.loads(out)["signal"]["kind"] == "import_name"


@pytest.mark.parametrize(
    "encoding", ["utf-8", "utf-8-sig", "utf-16"]
)  # Windows PowerShell's `>` writes UTF-16
def test_a_saved_traceback_is_read_whatever_wrote_it(tmp_path, index_file, settings, encoding):
    (tmp_path / "err.txt").write_bytes(ERROR.encode(encoding))
    (tmp_path / "freeze.txt").write_bytes("httpx==0.27.2\n".encode(encoding))
    args = ("--file", str(tmp_path / "err.txt"), "--freeze", str(tmp_path / "freeze.txt"))
    code, out = _deptime(index_file, settings, "explain", *args, PYTHONIOENCODING="cp1252")
    assert code == 0
    data = json.loads(out)
    assert data["signal"]["kind"] == "import_name"
    assert data["findings"][0]["installed_version"] == "0.27.2"
