"""Reading a project's pinned versions and what changed between two revisions (DT-CORE-66)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deptime.lockfiles import Change, Pins, changes, elsewhere, project_name, read_pins, unresolved

UV_LOCK = """version = 1
requires-python = ">=3.11"

[[package]]
name = "httpx"
version = "0.27.2"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "Pydantic_Core"
version = "2.20.1"

[[package]]
name = "my-project"
version = "0.1.0"
source = { editable = "." }
"""

POETRY_LOCK = """[[package]]
name = "numpy"
version = "1.26.4"
description = "Fundamental package for array computing in Python"
optional = false

[metadata]
lock-version = "2.0"
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_lockfiles_give_every_resolved_version(tmp_path):
    _write(tmp_path, {"uv.lock": UV_LOCK, "poetry.lock": POETRY_LOCK})
    pins = read_pins(tmp_path)
    assert pins.by_file["uv.lock"] == {"httpx": "0.27.2", "pydantic-core": "2.20.1"}  # not its own project
    assert pins.by_file["poetry.lock"] == {"numpy": "1.26.4"}
    assert pins.versions("Pydantic-Core") == {"uv.lock": "2.20.1"}


def test_requirements_pins_only_exact_versions(tmp_path):
    _write(
        tmp_path,
        {
            "requirements.txt": "\n".join(
                [
                    "# a comment",
                    "httpx==0.27.2  # pinned",
                    "Requests[socks]==2.31.0 ; python_version >= '3.8'",
                    "numpy>=1.20",
                    "pandas~=2.0",
                    "flask==2.*",
                    "-e .",
                    "--index-url https://example.invalid/simple",
                    "torch===2.1.0",
                    "openai==1.40.0 \\",
                    "    --hash=sha256:abc",
                    "git+https://github.com/x/y.git",
                    "-r requirements/base.txt",
                    "-r ../outside.txt",
                ]
            ),
            "requirements/base.txt": "pydantic==2.8.0\nhttpx==0.20.0\n",
            "requirements-dev.txt": "pytest==8.0.0\n",
        },
    )
    pins = read_pins(tmp_path)
    assert pins.by_file["requirements.txt"] == {
        "httpx": "0.27.2",  # its own pin wins over the included file's
        "requests": "2.31.0",
        "torch": "2.1.0",
        "openai": "1.40.0",
        "pydantic": "2.8.0",
    }
    assert pins.by_file["requirements/base.txt"] == {"pydantic": "2.8.0", "httpx": "0.20.0"}
    assert pins.by_file["requirements-dev.txt"] == {"pytest": "8.0.0"}


def test_requirements_does_not_follow_absolute_include(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("httpx==0.27.2\n")
    project = tmp_path / "project"
    _write(
        project,
        {
            "requirements.txt": f"requests==2.31.0\n-r {outside.as_posix()}\n-r /etc/outside.txt\n",
        },
    )
    assert read_pins(project).by_file == {"requirements.txt": {"requests": "2.31.0"}}


def test_pyproject_pins_from_project_groups_and_poetry(tmp_path):
    _write(
        tmp_path,
        {
            "pyproject.toml": """
[project]
name = "My_Project"
dependencies = ["httpx==0.27.2", "numpy>=1"]
[project.optional-dependencies]
ai = ["openai==1.40.0"]
[dependency-groups]
dev = ["pytest==8.0.0", {include-group = "lint"}]
lint = ["ruff>=0.5"]
[tool.poetry.dependencies]
python = "^3.11"
pandas = "2.2.2"
polars = "==1.0.0"
langchain = {version = "0.2.1", extras = ["openai"]}
scipy = "^1.11"
[tool.poetry.group.test.dependencies]
hypothesis = "6.100.0"
""",
        },
    )
    assert read_pins(tmp_path).by_file["pyproject.toml"] == {
        "httpx": "0.27.2",
        "openai": "1.40.0",
        "pytest": "8.0.0",
        "pandas": "2.2.2",
        "polars": "1.0.0",
        "langchain": "0.2.1",
        "hypothesis": "6.100.0",
    }
    assert project_name(tmp_path) == "my-project"


def test_a_broken_file_is_reported_not_guessed(tmp_path):
    _write(tmp_path, {"uv.lock": "this is [ not toml", "requirements.txt": "httpx==0.27.2\n"})
    pins = read_pins(tmp_path)
    assert "uv.lock" not in pins.by_file and pins.by_file["requirements.txt"] == {"httpx": "0.27.2"}
    assert pins.problems and pins.problems[0].startswith("uv.lock: TOMLDecodeError")


def test_changes_once_per_package_and_versions():
    base = Pins(
        {
            "uv.lock": {"httpx": "0.27.2", "gone": "1.0", "same": "2.0"},
            "requirements.txt": {"httpx": "0.27.2"},
        }
    )
    head = Pins(
        {"uv.lock": {"httpx": "0.28.1", "new": "1.0", "same": "2.0"}, "requirements.txt": {"httpx": "0.28.1"}}
    )
    assert changes(base, head) == [
        Change("httpx", "0.27.2", "0.28.1", "requirements.txt"),
        Change("gone", "1.0", None, "uv.lock"),
        Change("new", None, "1.0", "uv.lock"),
    ]
    assert changes(base, head, {"httpx"}) == [Change("httpx", "0.27.2", "0.28.1", "requirements.txt")]


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, {"svc/requirements.txt": "httpx==0.27.2\n", "svc/uv.lock": UV_LOCK, "README": "x"})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_a_revision_is_read_without_checking_it_out(repo):
    """A pull request's base and head: base from git, head from the working tree, in a subdirectory project."""
    svc = repo / "svc"
    (svc / "requirements.txt").write_text("httpx==0.28.1\n")
    (svc / "uv.lock").write_text(UV_LOCK.replace('version = "0.27.2"', 'version = "0.28.1"'))
    base, head = read_pins(svc, "HEAD"), read_pins(svc)
    assert base.by_file == {
        "uv.lock": {"httpx": "0.27.2", "pydantic-core": "2.20.1"},
        "requirements.txt": {"httpx": "0.27.2"},
    }
    assert changes(base, head) == [Change("httpx", "0.27.2", "0.28.1", "requirements.txt")]


def test_an_unknown_revision_is_an_error(repo):
    with pytest.raises(OSError):
        read_pins(repo, "no-such-rev")


def test_requirements_in_subdirectories_are_read_at_any_depth(tmp_path):
    """DT-CORE-71: Dependabot updates `python-backend/requirements.txt` with no directory in the title, and the Action
    runs at the root. Virtual environments, build output and hidden directories are left out."""
    _write(
        tmp_path,
        {
            "python-backend/requirements.txt": "openai==1.40.0\n",
            "tests/requirements-sdk.txt": "pytest==8.0.0\n",
            "services/api/requirements/prod.txt": "httpx==0.27.2\n",
            "docs/notes.txt": "httpx==0.1.0\n",  # neither named nor placed as a requirements file
            ".venv/lib/requirements.txt": "httpx==0.1.0\n",
            "venv/requirements.txt": "httpx==0.1.0\n",
            "node_modules/x/requirements.txt": "httpx==0.1.0\n",
            ".github/requirements.txt": "httpx==0.1.0\n",
        },
    )
    assert read_pins(tmp_path).by_file == {
        "python-backend/requirements.txt": {"openai": "1.40.0"},
        "tests/requirements-sdk.txt": {"pytest": "8.0.0"},
        "services/api/requirements/prod.txt": {"httpx": "0.27.2"},
    }


def test_a_subdirectory_requirements_update_is_read_from_the_repository_root(repo):
    """The same at a git revision: the root project sees the change to `svc/requirements.txt`."""
    (repo / "svc" / "requirements.txt").write_text("httpx==0.28.1\n")
    base, head = read_pins(repo, "HEAD"), read_pins(repo)
    assert base.by_file["svc/requirements.txt"] == {"httpx": "0.27.2"}
    assert changes(base, head) == [Change("httpx", "0.27.2", "0.28.1", "svc/requirements.txt")]


def test_lockfiles_in_subdirectories_are_read_at_any_depth(tmp_path):
    """DT-CORE-74: Renovate updates `llm/uv.lock` and `mcp/client/uv.lock` in one pull request, and the Action runs at
    the root. The root lockfile comes first; each lockfile's own project is no dependency."""
    _write(
        tmp_path,
        {
            "uv.lock": UV_LOCK,
            "llm/uv.lock": UV_LOCK.replace('"0.27.2"', '"0.28.1"').replace("my-project", "llm"),
            "mcp/client/poetry.lock": POETRY_LOCK,
            ".venv/uv.lock": UV_LOCK,
            "node_modules/x/poetry.lock": POETRY_LOCK,
        },
    )
    pins = read_pins(tmp_path)
    assert list(pins.by_file) == ["uv.lock", "llm/uv.lock", "mcp/client/poetry.lock"]
    assert pins.versions("httpx") == {"uv.lock": "0.27.2", "llm/uv.lock": "0.28.1"}
    assert pins.by_file["mcp/client/poetry.lock"] == {"numpy": "1.26.4"}


def test_a_subdirectory_lockfile_update_is_read_from_the_repository_root(repo):
    (repo / "svc" / "uv.lock").write_text(
        UV_LOCK.replace('version = "0.27.2"', 'version = "0.28.1"').replace('"0.1.0"', '"0.2.0"')
    )
    assert changes(read_pins(repo, "HEAD"), read_pins(repo)) == [
        Change("httpx", "0.27.2", "0.28.1", "svc/uv.lock")
    ]


def test_a_byte_order_mark_doesnt_hide_a_pin(tmp_path):
    """DT-CORE-81: Notepad saves `requirements.txt` with a BOM, which made its first line an invalid requirement."""
    bom = b"\xef\xbb\xbf"
    (tmp_path / "requirements.txt").write_bytes(bom + b"httpx==0.27.2\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "uv.lock").write_bytes(bom + UV_LOCK.encode())
    (tmp_path / "pyproject.toml").write_bytes(bom + b'[project]\nname = "My_Project"\n')
    pins = read_pins(tmp_path)
    assert pins.problems == []
    assert pins.by_file["requirements.txt"] == {"httpx": "0.27.2"} and "httpx" in pins.by_file["sub/uv.lock"]
    assert project_name(tmp_path) == "my-project"


def test_a_pyproject_with_the_wrong_shapes_is_reported_not_a_crash(tmp_path):
    """DT-CORE-80: `project = "x"` raised AttributeError out of `check-upgrade`, which exited 1 (a break)."""
    for text in ('project = "x"\n', "[project]\ndependencies = 3\n", 'dependency-groups = "dev"\n'):
        _write(tmp_path, {"pyproject.toml": text})
        pins = read_pins(tmp_path)
        assert "pyproject.toml" not in pins.by_file and pins.problems[0].startswith("pyproject.toml: "), text
    assert project_name(tmp_path) is None


def test_requirements_keeps_first_pin_when_package_is_listed_twice(tmp_path):
    _write(
        tmp_path,
        {
            "requirements.txt": 'numpy==2.1.0; python_version >= "3.9"\nnumpy==1.26.4; python_version < "3.9"\n',
        },
    )
    base = read_pins(tmp_path)
    assert base.by_file == {"requirements.txt": {"numpy": "2.1.0"}}

    _write(
        tmp_path,
        {
            "requirements.txt": 'numpy==2.2.0; python_version >= "3.9"\nnumpy==1.26.4; python_version < "3.9"\n',
        },
    )
    head = read_pins(tmp_path)
    assert changes(base, head) == [Change("numpy", "2.1.0", "2.2.0", "requirements.txt")]


# ----------------------------------------------------------------- one project's update in a repository (DT-CORE-100)
def _elsewhere(
    files: list[str], base: dict[str, str], head: dict[str, str], tmp_path: Path
) -> dict[str, str]:
    """Which of `files` the one change between two sets of pin files isn't checked against, and the file that says so."""
    _write(tmp_path / "a", base)
    _write(tmp_path / "b", head)
    pins = read_pins(tmp_path / "b")
    (change,) = changes(read_pins(tmp_path / "a"), pins)
    return elsewhere(change, files, pins)


def test_an_update_leaves_out_code_another_file_pins(tmp_path):
    files = ["a/main.py", "a/pkg/x.py", "b/main.py", "tools/run.py"]
    old, new = "httpx==0.27.2\n", "httpx==0.28.1\n"
    got = _elsewhere(
        files,
        {"a/requirements.txt": old, "b/requirements/prod.txt": old},
        {"a/requirements.txt": new, "b/requirements/prod.txt": old},
        tmp_path,
    )
    assert got == {"b/main.py": "b/requirements/prod.txt"}  # nothing pins httpx for tools/, so it is checked


def test_the_nearest_pin_decides(tmp_path):
    files = ["main.py", "svc/main.py", "svc/deep/x.py"]
    old, new = UV_LOCK, UV_LOCK.replace("0.27.2", "0.28.1")
    assert _elsewhere(
        files, {"uv.lock": old, "svc/uv.lock": old}, {"uv.lock": new, "svc/uv.lock": old}, tmp_path / "root"
    ) == {"svc/main.py": "svc/uv.lock", "svc/deep/x.py": "svc/uv.lock"}
    assert _elsewhere(
        files, {"uv.lock": old, "svc/uv.lock": old}, {"uv.lock": old, "svc/uv.lock": new}, tmp_path / "svc"
    ) == {"main.py": "uv.lock"}
    # two files of one project: either of them changing is its update
    dev = {"uv.lock": old, "requirements-dev.txt": "httpx==0.27.2\n"}
    assert _elsewhere(files, dev, {**dev, "uv.lock": new}, tmp_path / "dev") == {}


def test_a_workspace_member_that_names_a_range_follows_the_shared_lockfile(tmp_path):
    member = '[project]\nname = "b"\ndependencies = ["httpx>=0.27"]\n'
    base = {"uv.lock": UV_LOCK, "packages/b/pyproject.toml": member}
    head = {**base, "uv.lock": UV_LOCK.replace("0.27.2", "0.28.1")}
    assert _elsewhere(["packages/b/b.py", "main.py"], base, head, tmp_path) == {}


def test_a_sibling_that_names_a_range_is_its_own_project(tmp_path):
    member = '[project]\nname = "b"\ndependencies = ["httpx>=0.27"]\n'
    base = {"a/requirements.txt": "httpx==0.27.2\n", "b/pyproject.toml": member}
    head = {**base, "a/requirements.txt": "httpx==0.28.1\n"}
    assert _elsewhere(["a/a.py", "b/b.py"], base, head, tmp_path) == {"b/b.py": "b/pyproject.toml"}


def test_a_pin_file_with_no_code_beside_it_speaks_for_the_rest(tmp_path):
    """`docker/requirements.txt` is what the image installs: the code it runs is elsewhere."""
    base = {"docker/requirements.txt": "httpx==0.27.2\n", "requirements.txt": "httpx==0.27.2\n"}
    head = {**base, "docker/requirements.txt": "httpx==0.28.1\n"}
    assert _elsewhere(["src/app.py", "main.py"], base, head, tmp_path) == {}


# -------------------------------------------------------------- what a change says, or that it can't be read (DT-CORE-101)
def test_a_folder_with_an_accent_is_compared(repo):
    """`git ls-tree` quotes such a path, and macOS may store the accent apart from its letter, so the file read as added
    or removed and its update wasn't checked."""
    for name in ("caf\u00e9", "cre\u0300me", "two words"):
        _write(repo, {f"{name}/requirements.txt": "openai==1.0.0\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "accents")
    for name in ("caf\u00e9", "cre\u0300me", "two words"):
        _write(repo, {f"{name}/requirements.txt": "openai==1.1.0\n"})
    (change,) = changes(read_pins(repo, "HEAD"), read_pins(repo))
    assert (change.package, change.from_version, change.to_version) == ("openai", "1.0.0", "1.1.0")
    assert len(change.files) == 3


def test_more_names_a_requirements_file_goes_by(tmp_path):
    names = [
        "requirements.in",
        "dev-requirements.txt",
        "test_requirements.txt",
        "constraints.txt",
        "requirements/base.in",
    ]
    _write(tmp_path, dict.fromkeys([*names, "svc/requirements-dev.in"], "httpx==0.27.2\n"))
    _write(tmp_path, {"docs/notes.in": "httpx==0.1\n", "requirements.md": "httpx==0.1\n"})
    assert set(read_pins(tmp_path).by_file) == {*names, "svc/requirements-dev.in"}


def test_a_pyproject_in_a_subdirectory_is_read(tmp_path):
    text = '[project]\nname = "x"\ndependencies = ["httpx==0.27.2", "openai>=1"]\n'
    _write(tmp_path, {"svc/pyproject.toml": text, ".venv/x/pyproject.toml": text})
    pins = read_pins(tmp_path)
    assert pins.by_file == {"svc/pyproject.toml": {"httpx": "0.27.2"}}
    assert pins.ranges == {"svc/pyproject.toml": {"openai": ">=1"}}


def test_a_requirements_file_powershell_wrote_is_read(repo):
    """`pip freeze > requirements.txt` in Windows PowerShell 5 writes UTF-16."""
    path = repo / "win" / "requirements.txt"
    path.parent.mkdir()
    path.write_bytes("openai==1.0.0\r\n".encode("utf-16"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "win")
    path.write_bytes("openai==1.1.0\r\n".encode("utf-16"))
    assert changes(read_pins(repo, "HEAD"), read_pins(repo)) == [
        Change("openai", "1.0.0", "1.1.0", "win/requirements.txt")
    ]


def test_a_lockfile_with_two_versions_of_a_package_shows_either_changing():
    """uv.lock keeps one per range of Pythons; only the last was read."""

    def pins(*versions: str) -> Pins:
        return Pins({"uv.lock": {"numpy": versions[-1]}}, {"uv.lock": {"numpy": versions}})

    def got(old: tuple, new: tuple) -> list[tuple]:
        return [(c.from_version, c.to_version) for c in changes(pins(*old), pins(*new))]

    assert got(("1.26.4", "2.1.0"), ("1.26.4", "2.1.0")) == []
    assert got(("1.26.3", "2.1.0"), ("1.26.4", "2.1.0")) == [("1.26.3", "1.26.4")]
    assert got(("1.26.3", "2.0.0"), ("1.26.4", "2.1.0")) == [("1.26.3", "1.26.4"), ("2.0.0", "2.1.0")]
    assert got(("1.26.4", "2.1.0"), ("2.1.0",)) == [("1.26.4", "2.1.0")]  # that Python moves up too
    assert got(("1.26.4",), ("1.26.4", "2.1.0")) == [("1.26.4", "2.1.0")]


def test_two_versions_are_read_from_a_lockfile(tmp_path):
    two = UV_LOCK + '\n[[package]]\nname = "httpx"\nversion = "0.28.1"\n'
    _write(tmp_path, {"uv.lock": two})
    pins = read_pins(tmp_path)
    assert pins.by_file["uv.lock"]["httpx"] == "0.28.1"
    assert pins.several == {"uv.lock": {"httpx": ("0.27.2", "0.28.1")}}


def test_a_pin_that_moves_to_another_file_of_the_project_is_one_update():
    base = Pins(
        {"requirements.txt": {"httpx": "0.27.2", "openai": "1.0"}, "b/requirements.txt": {"numpy": "1.26"}}
    )
    head = Pins({"uv.lock": {"httpx": "0.28.1", "openai": "1.0"}, "c/uv.lock": {"numpy": "2.0"}})
    assert changes(base, head) == [
        Change("numpy", "1.26", None, "b/requirements.txt"),  # two projects: no update
        Change("numpy", None, "2.0", "c/uv.lock"),
        Change("httpx", "0.27.2", "0.28.1", "uv.lock"),
    ]


def test_a_pin_that_moves_to_a_file_that_named_a_range_is_one_update():
    base = Pins({"requirements.txt": {"httpx": "0.27.2"}}, ranges={"pyproject.toml": {"httpx": ">=0.27"}})
    head = Pins({"pyproject.toml": {"httpx": "0.28.1"}})
    assert changes(base, head) == [Change("httpx", "0.27.2", "0.28.1", "pyproject.toml")]


def _unresolved(repo: Path, head: dict[str, str]) -> list[str]:
    _write(repo, head)
    return unresolved(read_pins(repo, "HEAD"), read_pins(repo), {"httpx", "pydantic-core", "openai"})


PYPROJECT = '[project]\nname = "x"\ndependencies = ["httpx{}", "left-pad>=1"]\n'


def test_a_range_that_changes_is_named(tmp_path):
    _git(tmp_path, "init", "-q")
    _write(
        tmp_path,
        {"pyproject.toml": PYPROJECT.format(">=0.27,<0.28"), "svc/requirements.txt": "openai==1.0\n"},
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    assert _unresolved(tmp_path, {}) == []
    want = ["pyproject.toml: httpx <0.28,>=0.27 → <0.29,>=0.28"]
    assert _unresolved(tmp_path, {"pyproject.toml": PYPROJECT.format(">=0.28,<0.29")}) == want
    # from an exact version to a range: no update that can be checked, and not a package removed
    assert _unresolved(tmp_path, {"svc/requirements.txt": "openai>=1.1\n"})[1:] == [
        "svc/requirements.txt: openai ==1.0 → >=1.1"
    ]
    names = [c.package for c in changes(read_pins(tmp_path, "HEAD"), read_pins(tmp_path))]
    assert names == []


def test_a_range_beside_a_lockfile_is_read_from_the_lockfile(repo):
    _write(
        repo,
        {
            "svc/pyproject.toml": PYPROJECT.format(">=0.27"),
            "svc/m/pyproject.toml": PYPROJECT.format(">=0.27"),
        },
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ranges")
    head = {
        "svc/pyproject.toml": PYPROJECT.format(">=0.28"),
        "svc/m/pyproject.toml": PYPROJECT.format(">=0.28"),
    }
    assert _unresolved(repo, head) == []


def test_a_changed_file_deptime_doesnt_read_is_named(repo):
    lock = '{{"default": {{"openai": {{"version": "=={}"}}, "left-pad": {{}}}}}}'
    setup = "from setuptools import setup\nsetup(install_requires=['openai>={}'])\nX = {}\n"
    _write(
        repo,
        {
            "Pipfile.lock": lock.format("1.0"),
            "a/pdm.lock": 'name = "openai"\nversion = "1.0"\n',
            "a/setup.py": setup.format(1, 1),
            "b/setup.py": setup.format(1, 1),
            "svc/pylock.toml": 'name = "httpx"\nversion = "0.27.2"\n',
            "c/pdm.lock": 'name = "left-pad"\nversion = "1.0"\n',
        },
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "locks")
    assert _unresolved(repo, {}) == []
    got = _unresolved(
        repo,
        {
            "Pipfile.lock": lock.format("1.1"),
            "a/pdm.lock": 'name = "openai"\nversion = "1.1"\n',
            "a/setup.py": setup.format(2, 1),
            "b/setup.py": setup.format(1, 2),  # another line changed
            "svc/pylock.toml": 'name = "httpx"\nversion = "0.28.1"\n',  # uv.lock beside it says the version
            "c/pdm.lock": 'name = "left-pad"\nversion = "1.1"\n',  # nothing DepTime covers
        },
    )
    assert got == ["Pipfile.lock: openai", "a/pdm.lock: openai", "a/setup.py: openai"]


# ------------------------------------------------- code a changed line could break unnoticed (DT-QA-32)
@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_a_byte_order_mark_is_no_part_of_a_file_at_a_revision(repo, encoding):
    """git gives the file's raw bytes: with the mark kept, the first line of requirements.txt is no requirement."""
    for path in (repo / "svc" / "requirements.txt", repo / "svc" / "uv.lock"):
        path.write_text(path.read_text(), encoding=encoding)
    _git(repo, "commit", "-qam", "saved by a Windows editor")
    pins = read_pins(repo, "HEAD")
    assert not pins.problems
    assert pins.by_file["svc/requirements.txt"] == {"httpx": "0.27.2"}
    assert pins.by_file["svc/uv.lock"]["httpx"] == "0.27.2"


def test_poetrys_dev_dependencies_are_pins(tmp_path):
    _write(
        tmp_path,
        {
            "pyproject.toml": '[tool.poetry.dependencies]\na = "1.0"\n\n[tool.poetry.dev-dependencies]\nb = "2.0"\n'
        },
    )
    assert read_pins(tmp_path).by_file["pyproject.toml"] == {"a": "1.0", "b": "2.0"}
