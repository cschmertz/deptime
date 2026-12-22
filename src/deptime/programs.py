"""The other programs DepTime starts: `git`, to read a project's files, and `gh`, to verify an index download.

The project being checked has no say in which program runs or in what git starts for it. DepTime reads code it doesn't
trust (a pull request's, a fresh clone's), so every call goes through here (`tests/test_programs.py`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

# Settings on the command line win over the repository's own `config`. `core.fsmonitor` names a program git runs to list
# files; `safe.bareRepository` keeps git from using a repository that is committed inside another (git 2.38).
_GIT_SETTINGS = ("-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit")
# With this set, git doesn't fetch a partial clone's missing files while it reads them (git 2.45).
_NO_FETCH = "GIT_NO_LAZY_FETCH"


def find(name: str) -> str | None:
    """The full path of the program `name`, from the absolute folders on PATH only. By name alone, Windows would look
    in the current directory first."""
    if sys.platform == "win32":
        # Read by `shutil.which`, and by the programs started from here.
        os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")
        name += ".exe"  # what Windows itself looks for; a `.cmd` would be run through the shell
    folders = [f for f in os.environ.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(f)]
    return shutil.which(name, path=os.pathsep.join(folders))


def git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """What `git <args>` prints, run in `root`; OSError with git's reason when it can't be run or fails.

    git fetches nothing: a repository's own settings say how, and with which program. A user who trusts the partial
    clone they are in sets git's own GIT_NO_LAZY_FETCH=0 (the GitHub Action does)."""
    out = _run(root, *args, stdin=stdin)
    if out.returncode != 0:
        reason = out.stderr.decode("utf-8", "replace").strip() or f"git {' '.join(args)} failed"
        raise OSError(reason + partial_clone_hint(root))
    return out.stdout


def partial_clone_hint(root: Path) -> str:
    """How to let git fetch what it lacks, when `root` is a partial clone and the user hasn't said; else ""."""
    if _NO_FETCH in os.environ:
        return ""
    if _run(root, "config", "--get-regexp", r"^remote\..*\.promisor$").returncode != 0:
        return ""
    return f" (a partial clone: set {_NO_FETCH}=0 to let git fetch what it lacks)"


def _run(root: Path, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    program = find("git")
    if program is None:
        raise FileNotFoundError("git isn't on PATH")
    command = [program, *_GIT_SETTINGS, "-C", str(root), *args]
    return subprocess.run(command, input=stdin, capture_output=True, env={_NO_FETCH: "1", **os.environ})
