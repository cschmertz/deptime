"""What the upgrade check reads and how its report says it (DT-CORE-109, DT-CORE-110)."""

import subprocess

import pytest

from deptime import cli, snippet
from deptime.config import PackageSpec, Settings
from deptime.index.store import IndexStore
from deptime.ingest.snapshot import ApiSnapshot, SymbolRecord
from deptime.models import SymbolQuery
from deptime.query import DepTime
from deptime.upgrade import check_upgrade, project_files, to_annotations, to_markdown
from tests.test_query import POLICY, _catch_all, _param
from tests.test_upgrade import _change


def _members(code: str) -> list[tuple[str, int]]:
    """(attribute, line) of each attribute read off a `httpx.Client()` the code builds."""
    uses = snippet.uses_in("import httpx\n" + code, ("httpx",))
    return [(s.key[1], s.line) for s in uses.sites if isinstance(s.key, tuple)]


def _paths(code: str) -> list[tuple[str, int]]:
    uses = snippet.uses_in(code, ("httpx",))
    return [(s.key, s.line) for s in uses.sites if isinstance(s.key, str) and s.key != "httpx"]


# ---------------------------------------------------------------- which object a name is (U8)
@pytest.mark.parametrize(
    "code",
    {
        "another function": "def a():\n    c = httpx.Client()\n\ndef b(c: list):\n    c.append(1)\n",
        "one annotated as something else": "def b(c: list[httpx.Client]):\n    c.append(1)\n",
        "one of two types": "def b(c: httpx.Client | list):\n    c.append(1)\n",
        "another function's own": "def a():\n    c = httpx.Client()\n\ndef b():\n    c = make()\n    c.append(1)\n",
        "a global by that name": "c = httpx.Client()\ndef b():\n    for c in rows:\n        c.append(1)\n",
        "assigned later in it": "c = httpx.Client()\ndef b(x):\n    if x:\n        c.append(1)\n    c = []\n",
        "for": "c = httpx.Client()\nfor c in rows:\n    c.append(1)\n",
        "annotated": "c = httpx.Client()\nc: list = []\nc.append(1)\n",
        "unpacked": "c = httpx.Client()\nc, n = [], 0\nc.append(1)\n",
        "starred": "c = httpx.Client()\nn, *c = rows\nc.append(1)\n",
        "with": "c = httpx.Client()\nwith open('x') as c:\n    c.append(1)\n",
        "with a tuple": "c = httpx.Client()\nwith two() as (c, d):\n    c.append(1)\n",
        "walrus": "c = httpx.Client()\nif (c := rows()):\n    c.append(1)\n",
        "except": "c = httpx.Client()\ntry:\n    f()\nexcept ValueError as c:\n    c.append(1)\n",
        "import": "c = httpx.Client()\nimport c\nc.append(1)\n",
        "from import": "c = httpx.Client()\nfrom x import y as c\nc.append(1)\n",
        "a function of that name": "c = httpx.Client()\ndef c():\n    pass\nc.append(1)\n",
        "a class of that name": "c = httpx.Client()\nclass c:\n    pass\nc.append(1)\n",
        "del": "c = httpx.Client()\ndel c\nc.append(1)\n",
        "a comprehension": "c = httpx.Client()\nx = [c.append(1) for c in rows]\n",
        "a lambda": "c = httpx.Client()\nx = lambda c: c.append(1)\n",
        "a class body": "class A:\n    c = httpx.Client()\nc.append(1)\n",
    }.values(),
)
def test_a_name_that_is_something_else_isnt_the_package_object(code):
    assert [m for m in _members(code) if m[0] == "append"] == []


@pytest.mark.parametrize(
    ("code", "line"),
    [
        ("c = httpx.Client()\ndef b():\n    c.close()\n", 4),
        ("def a():\n    global c\n    c = httpx.Client()\ndef b():\n    c.close()\n", 6),
        ("def a():\n    c = httpx.Client()\n    def inner():\n        c.close()\n", 5),
        (
            "def a():\n    c = None\n    def inner():\n        nonlocal c\n        c = httpx.Client()\n    c.close()\n",
            7,
        ),
        ("c: httpx.Client = httpx.Client()\nc.close()\n", 3),
        ("if (c := httpx.Client()):\n    c.close()\n", 3),
        ("c = httpx.Client()\nx = [c.close() for r in rows]\n", 3),
        ("c = httpx.Client()\nc.timeout = 5\nc.close()\n", 4),
        ("c = httpx.Client()\nc += 1\nc.close()\n", 4),
        ("with httpx.Client() as c:\n    c.close()\n", 3),
        ("def b(c: httpx.Client):\n    c.close()\n", 3),
        ("def b(*, c: httpx.Client | None = None):\n    c.close()\n", 3),
        ("def b(c: Optional[httpx.Client]):\n    c.close()\n", 3),
        ("def b(c: 'httpx.Client'):\n    c.close()\n", 3),
        ("c: httpx.Client = make()\nc.close()\n", 3),
        ("c = httpx.Client()\nfor r in rows:\n    c.close()\n", 4),
    ],
)
def test_a_name_that_is_the_object_still_is(code, line):
    assert ("close", line) in _members(code)


def test_an_import_of_something_else_in_one_branch_keeps_the_packages():
    code = "if gpu:\n    import cupy as h\nelse:\n    import httpx as h\nh.Client()\n"
    assert ("httpx.Client", 5) in _paths(code)
    code = "if cpu:\n    import httpx as h\nelse:\n    import cupy as h\nh.Client()\n"
    assert ("httpx.Client", 5) in _paths(code)
    code = "try:\n    from httpx import Client\nexcept ImportError:\n    from other import Client\nClient()\n"
    assert _paths(code)[-1] == ("httpx.Client", 5)


def test_a_function_that_imports_the_package_keeps_the_name_to_itself():
    code = "def a():\n    from httpx import Client\n    Client()\ndef b(Client):\n    Client()\n"
    assert _paths(code) == [("httpx.Client", 2), ("httpx.Client", 3)]


# ---------------------------------------------------------------- what can't be read is said (U6)
def test_a_star_import_is_listed_as_not_read(dt):
    code = {"a.py": "from httpx import *\nOldThing()\n", "b.py": "from os import *\nimport httpx\n"}
    res = check_upgrade(dt, "p", code, [_change("0.27.2", "0.28.1")])
    (n,) = res.checked[0].notices
    assert (n.path, n.status, [(at.file, at.line) for at in n.locations]) == (
        "httpx",
        "unknown",
        [("a.py", 1)],
    )
    assert res.breaks == 0 and "aren't read" in to_markdown(res)
    got = dt.check_symbols("httpx", "0.28.1", [], code="from httpx import *\nOldThing()\n")
    assert "The names `from httpx import *` brings aren't read." in got.note


# ---------------------------------------------------------------- which files are read (U9)
def test_tracked_files_are_read_whatever_their_folder_is_called(tmp_path):
    files = ("a.py", "env/trading.py", "build/make.py", "dist/x.py", "venv/lib/python3.12/site-packages/y.py")
    files += ("node_modules/z.py", "build/lib/pkg/a.py", "env2/lib/w.py", ".venv/bin/v.py")
    for rel in files:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    (tmp_path / ".venv/pyvenv.cfg").write_text("")
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    assert project_files(tmp_path) == [
        "a.py",
        "env/trading.py",
        "env2/lib/w.py",
    ]  # nothing tracked: build output
    subprocess.run([*git, "add", "-f", "."], check=True)
    assert project_files(tmp_path) == [
        "a.py",
        "build/make.py",
        "dist/x.py",
        "env/trading.py",
        "env2/lib/w.py",
    ]
    (tmp_path / ".git").rename(tmp_path / "not-git")
    assert project_files(tmp_path) == ["a.py", "env/trading.py", "env2/lib/w.py"]


# ---------------------------------------------------------------- keywords a catch-all takes (J2-2)
def test_a_keyword_the_old_release_took_the_same_way_is_counted_not_listed():
    """marshmallow's `fields.List(required=)` goes into `**metadata` at both versions: 18 such lines hid the breaks."""
    dt = _catch_all()
    code = {"a.py": "import sqa\nsqa.create_engine('u', echo_pool=1)\nsqa.Table('t', None, schema='s')\n"}
    res = check_upgrade(
        dt, "p", code, [_change("2.0.0", "1.4.0", "sqa")]
    )  # 1.4's `Table` doesn't name `schema`
    unknown = {n.kwarg: n.same_before for n in res.checked[0].notices if n.status == "unknown"}
    assert unknown == {"schema": False, "echo_pool": True}
    report = to_markdown(res)
    assert "- `sqa.Table(schema=)`: the signature" in report
    assert "`sqa.create_engine(echo_pool=)`: the signature" not in report
    assert (
        "1 keyword goes through `**kwargs` at both versions the same way, so nothing shows a change: "
        "`sqa.create_engine(echo_pool=)`." in report
    )
    hand = report.split("For a coding agent", 1)[1]
    assert "schema=" in hand and "echo_pool" not in hand


# ---------------------------------------------------------------- the report's words (U11, U12, K10)
def test_nothing_read_isnt_no_breaks_found(dt):
    code = {"httpx/__init__.py": "", "a.py": "import httpx\nhttpx.OldThing()\n"}
    report = to_markdown(check_upgrade(dt, "p", code, [_change("0.27.2", "0.28.1")]))
    assert "No breaks found" not in report
    assert "**Not checked:** httpx 0.27.2 → 0.28.1. The project defines its own" in report


def _lib(*versions: tuple[str, list]) -> DepTime:
    spec = PackageSpec(name="lib", import_names=("lib",), tier="B")
    store = IndexStore.memory()
    store.rebuild_package(
        spec,
        [
            ApiSnapshot(
                "lib",
                v,
                ["lib"],
                {
                    "lib": SymbolRecord("lib", "module", "lib"),
                    "lib.f": SymbolRecord("lib.f", "function", "lib.f", ps),
                },
            )
            for v, ps in versions
        ],
    )
    from deptime.config import Coverage

    return DepTime(store, Coverage(POLICY, (spec,)))


def test_an_argument_that_became_required_isnt_called_gone():
    """`MetaData.reflect` read "Last in 1.4.54, gone in 2.0.0", as if the method were."""
    dt = _lib(
        ("1.0", [_param("n", "positional or keyword", "1")]),
        ("2.0", [_param("n", "positional or keyword", None)]),
    )
    report = to_markdown(
        check_upgrade(dt, "p", {"a.py": "import lib\nlib.f()\n"}, [_change("1.0", "2.0", "lib")])
    )
    assert "requires `n` at 2.0" in report and "gone in" not in report
    assert "Not required up to 1.0, required from 2.0." in report


def test_a_sentence_ends_with_one_full_stop():
    dt = _lib(
        ("1.0", [_param("a", "positional or keyword"), _param("b", "positional or keyword")]),
        ("2.0", [_param("a", "positional or keyword")]),
    )
    code = {"a.py": "import lib\nlib.f(1, 2)\n"}
    result = check_upgrade(dt, "p", code, [_change("1.0", "2.0", "lib")])
    report = to_markdown(result)
    assert "took 2. At `a.py:2`." in report and ".." not in report.replace("...", "")
    assert ".." not in to_annotations(result)


# ---------------------------------------------------------------- settings and files (U10, K11)
def test_a_setting_that_isnt_a_number_exits_2_with_its_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEPTIME_HOME", str(tmp_path))
    monkeypatch.setenv("DEPTIME_INDEX_MAX_AGE_HOURS", "1d")
    assert cli.main(["check-upgrade", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "DEPTIME_INDEX_MAX_AGE_HOURS" in err and "whole number" in err and "Traceback" not in err
    with pytest.raises(ValueError, match="DEPTIME_INDEX_MAX_AGE_HOURS"):
        Settings.from_env()


def test_explain_reads_any_file_and_names_one_that_isnt_there(tmp_path, settings, monkeypatch, capsys):
    monkeypatch.setattr(cli.Settings, "from_env", classmethod(lambda cls: settings))
    assert cli.main(["explain", "--file", str(tmp_path / "nope.txt")]) == 2
    err = capsys.readouterr().err
    assert "nope.txt" in err and "Traceback" not in err
    log = tmp_path / "log.txt"
    log.write_bytes(b"caf\xe9\nImportError: cannot import name 'OldThing' from 'httpx'\n")
    assert cli.main(["explain", "--file", str(log)]) == 0


def test_check_symbols_reads_an_annotated_name(dt):
    code = "import httpx\nc: httpx.Client = httpx.Client()\nc.nope()\n"
    got = dt.check_symbols("httpx", "0.28.1", [SymbolQuery(path="httpx.URL")], code=code)
    assert "httpx.Client.nope" in {r.path for r in got.results}
