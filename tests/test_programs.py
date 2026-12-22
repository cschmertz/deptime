"""The programs DepTime starts, `git` and `gh`, and the checked project's say in it: none."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deptime import cli
from deptime.index import distribution
from tests.test_upgrade import CODE, _put, _repo

WINDOWS = sys.platform == "win32"


def _check(monkeypatch, settings, *args: str) -> int:
    monkeypatch.setattr(cli.Settings, "from_env", classmethod(lambda cls: settings))
    return cli.main(["check-upgrade", *args])


def _updated(root: Path) -> Path:
    """A repository whose httpx update breaks `a.py`; only git knows that `ignored/` isn't the project's."""
    _repo(root, {"requirements.txt": "httpx==0.27.2\n", "a.py": CODE, ".gitignore": "ignored/\n"})
    _put(root, {"requirements.txt": "httpx==0.28.1\n", "ignored/b.py": CODE})
    return root


def _plant(folder: Path, name: str) -> None:
    """A program called `name` that isn't the real one: it knows no `--version`."""
    if WINDOWS:
        shutil.copyfile(Path(os.environ["SYSTEMROOT"]) / "System32/where.exe", folder / f"{name}.exe")
    else:
        (folder / name).write_text("#!/bin/sh\necho planted\nexit 1\n")
        (folder / name).chmod(0o755)


# Windows looks in the current directory first, whatever PATH says; elsewhere only a PATH that names it does.
@pytest.mark.parametrize("on_path", [*([None] if WINDOWS else []), ".", ""])
def test_programs_come_from_path_not_from_the_current_directory(
    tmp_path, settings, monkeypatch, capsys, on_path
):
    proj = _updated(tmp_path / "proj")
    for name in ("git", "gh"):
        _plant(proj, name)
    monkeypatch.chdir(proj)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    if on_path is not None:
        monkeypatch.setenv("PATH", os.pathsep.join([on_path, os.environ["PATH"]]))
    plain = subprocess.run(["git", "--version"], capture_output=True, text=True)
    assert not plain.stdout.startswith("git version")  # the premise: a plain call runs the planted one

    assert _check(monkeypatch, settings, ".", "--format", "json") == 1
    (pkg,) = json.loads(capsys.readouterr().out)["checked"]
    assert {loc["file"] for b in pkg["breaks"] for loc in b["locations"]} == {"a.py"}
    gh = distribution._find_gh()
    assert gh is None or (os.path.isabs(gh) and Path(gh).parent != proj)


def test_no_git_is_said_and_a_named_update_is_still_checked(tmp_path, settings, monkeypatch, capsys):
    proj = _updated(tmp_path / "proj")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert _check(monkeypatch, settings, str(proj)) == 2
    assert "git isn't on PATH" in capsys.readouterr().err
    args = ("--package", "httpx", "--from", "0.27.2", "--to", "0.28.1")
    assert _check(monkeypatch, settings, str(proj), *args) == 1


@pytest.fixture
def program(tmp_path):
    """(what to put in a git config, the file that is there once git has run it)."""
    ran = tmp_path / "ran"
    script = tmp_path / "program.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{ran.as_posix()}'\nexit 1\n", newline="\n")
    script.chmod(0o755)
    return script.as_posix(), ran


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def test_a_file_monitor_named_by_the_project_is_not_run(tmp_path, settings, monkeypatch, capsys, program):
    command, ran = program
    proj = _updated(tmp_path / "proj")
    _git(proj, "config", "core.fsmonitor", command)
    _git(proj, "ls-files", "--others")
    assert ran.exists()  # the premise: a plain call runs it
    ran.unlink()
    assert _check(monkeypatch, settings, str(proj)) == 1
    assert "`a.py:3`" in capsys.readouterr().out
    assert not ran.exists()


def test_a_bare_repository_inside_a_project_is_not_used(tmp_path, settings, monkeypatch, capsys, program):
    command, ran = program
    api = tmp_path / "proj" / "api"
    _put(
        api,
        {
            "HEAD": "ref: refs/heads/main\n",
            "config": f"[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n\tfsmonitor = {command}\n",
            "objects/.keep": "",
            "refs/heads/.keep": "",
            "requirements.txt": "httpx==0.28.1\n",
            "a.py": CODE,
        },
    )
    _repo(tmp_path / "proj", {})
    _git(api, "ls-files", "--others")
    assert ran.exists()
    ran.unlink()
    assert (
        _check(monkeypatch, settings, str(api), "--package", "httpx", "--from", "0.27.2", "--to", "0.28.1")
        == 1
    )
    assert _check(monkeypatch, settings, str(api)) == 2  # no revision to compare with, and that is said
    assert "bare repository" in capsys.readouterr().err
    assert not ran.exists()


def _partial(proj: Path, url: str) -> None:
    """Turn `proj` into a partial clone of `url` that lacks its committed requirements.txt."""
    blob = _git(proj, "rev-parse", "HEAD:requirements.txt").stdout.strip()
    loose = proj / ".git/objects" / blob[:2] / blob[2:]
    loose.chmod(0o644)
    loose.unlink()
    for key, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        "remote.origin.url": url,
    }.items():
        _git(proj, "config", key, value)


def test_a_missing_file_is_not_fetched_unless_asked(tmp_path, settings, monkeypatch, capsys, program):
    command, ran = program
    proj = _updated(tmp_path / "proj")
    _partial(proj, "ssh://host.invalid/x")
    _git(proj, "config", "core.sshCommand", command)
    monkeypatch.delenv("GIT_NO_LAZY_FETCH", raising=False)
    _git(proj, "cat-file", "-p", "HEAD:requirements.txt")
    assert ran.exists()
    ran.unlink()
    assert _check(monkeypatch, settings, str(proj)) == 2
    err = capsys.readouterr().err
    assert "requirements.txt" in err and "partial clone" in err and "GIT_NO_LAZY_FETCH=0" in err
    assert not ran.exists()


def test_a_partial_clone_is_read_when_git_may_fetch(tmp_path, settings, monkeypatch, capsys):
    origin = _updated(tmp_path / "origin")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    shutil.copytree(origin, tmp_path / "proj")
    _partial(tmp_path / "proj", origin.as_uri())
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "0")
    assert _check(monkeypatch, settings, str(tmp_path / "proj")) == 1
    assert "httpx 0.27.2 → 0.28.1" in capsys.readouterr().out


def test_a_linked_worktree_of_a_bare_repository_is_still_read(tmp_path, settings, monkeypatch):
    origin = _updated(tmp_path / "origin")
    subprocess.run(["git", "clone", "-q", "--bare", str(origin), str(tmp_path / "x.git")], check=True)
    proj = tmp_path / "proj"
    subprocess.run(["git", "-C", str(tmp_path / "x.git"), "worktree", "add", "-q", str(proj)], check=True)
    _put(proj, {"requirements.txt": "httpx==0.28.1\n"})
    assert _check(monkeypatch, settings, str(proj)) == 1
