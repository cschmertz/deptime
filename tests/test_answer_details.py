"""Small things an answer says about what it was given, and what it can't read (DT-CORE-108)."""

import pytest

from deptime.config import Coverage, PackageSpec
from deptime.index.store import IndexStore
from deptime.ingest.snapshot import ApiSnapshot, ClassRecord, SymbolRecord
from deptime.models import SymbolQuery
from deptime.query import DepTime, _stdlib_member, parse_installed
from tests.test_query import POLICY, _param


def _rec(path: str, kind: str = "function", canonical: str | None = None, params=None) -> SymbolRecord:
    return SymbolRecord(
        path, kind, canonical or path, [] if params is None and kind == "function" else params
    )


def _dt(spec: PackageSpec, *snaps: ApiSnapshot) -> DepTime:
    store = IndexStore.memory()
    store.rebuild_package(spec, list(snaps))
    return DepTime(store, Coverage(POLICY, (spec,)))


# ---------------------------------------------------------------- standard-library bases (Q11)
def test_a_typing_alias_is_the_class_it_stands_for():
    """pypdf's `PageObject` is a `typing.Dict`: `extractText`, gone in 4.0, read "can't tell"."""
    assert _stdlib_member("typing.Dict", "items") is True
    assert _stdlib_member("typing.Dict", "extractText") is False
    assert _stdlib_member("typing_extensions.List", "append") is True
    assert _stdlib_member("typing.MutableMapping", "setdefault") is True
    assert _stdlib_member("typing.AsyncContextManager", "nope") is False
    assert _stdlib_member("typing.NamedTuple", "_asdict") is None  # a function


@pytest.mark.parametrize(
    ("base", "said"),
    [
        ("ast.NodeVisitor", "`ast.NodeVisitor`, in the standard library, which DepTime can't check here"),
        ("other.Base", "`other.Base`, from another distribution DepTime can't check here"),
    ],
)
def test_an_unread_base_is_called_what_it_is(base, said):
    spec = PackageSpec(name="sb", import_names=("sb",), tier="B", own_members=True)
    symbols = {"sb": _rec("sb", "module"), "sb.C": _rec("sb.C", "class")}
    classes = {"sb.C": ClassRecord("sb.C", [], external=[base])}
    snap = ApiSnapshot("sb", "1.0", ["sb"], symbols, own_members=True, classes=classes)
    (got,) = _dt(spec, snap).check_symbols("sb", "1.0", [SymbolQuery(path="sb.C.x")]).results
    assert got.status == "unknown" and said in got.hint


# ---------------------------------------------------------------- the class that defines a member (Q12)
def test_a_member_is_explained_at_its_defining_class_only_while_that_class_had_it():
    """pydantic-ai 0.7 moved `run_sync` to a new `AbstractAgent`: 0.0.12's missing `Agent.run_sync` isn't "added in 0.7"."""
    spec = PackageSpec(name="df", import_names=("df",), tier="B")

    def release(version: str, moved: bool, run: bool = True) -> ApiSnapshot:
        home = "df.Base" if moved else "df.Agent"
        s = {"df": _rec("df", "module"), "df.Agent": _rec("df.Agent", "class")}
        if run:
            s["df.Agent.run"] = _rec("df.Agent.run", canonical=f"{home}.run")
        if moved:
            s |= {"df.Base": _rec("df.Base", "class")}
            if run:
                s["df.Base.run"] = _rec("df.Base.run")
        return ApiSnapshot("df", version, ["df"], s)

    error = "AttributeError: 'Agent' object has no attribute 'run'"
    late = _dt(spec, release("1.0", False), release("2.0", True))
    assert [f.symbol for f in late.explain_error(error, {"df": "1.0"}).findings] == ["df.Agent.run"]
    always = _dt(spec, release("1.0", True), release("2.0", True, run=False))
    (f, *_) = always.explain_error(error, {"df": "2.0"}).findings
    assert (f.symbol, f.issue) == ("df.Base.run", "symbol_removed")


# ---------------------------------------------------------------- versions (Q13)
def test_diff_versions_says_which_release_it_read_for_each_end(dt):
    note = dt.diff_versions("httpx", "0.26.0", "0.28.0rc1").note
    assert "to_version 0.28.0rc1 resolved to nearest indexed release 0.27.2." in note
    assert (
        "from_version 0.27.0 resolved to nearest indexed release 0.26.0."
        in dt.diff_versions("httpx", "0.27.0").note
    )
    assert dt.diff_versions("httpx", "0.26.0", "0.28.1").note is None


def test_an_impossible_date_isnt_read_as_one(dt):
    got = dt.diff_versions("httpx", "2024-13-45")
    assert got.events == [] and "2024-13-45 isn't a date" in got.note
    assert dt.diff_versions("httpx", "2024-06-01").events != []


# ---------------------------------------------------------------- "changed the same way" (Q14)
def test_names_that_never_changed_arent_said_to_have_changed_the_same_way():
    spec = PackageSpec(name="hf", import_names=("hf",), tier="B")

    def release(version: str, *params: str) -> ApiSnapshot:
        sig = [_param(p) for p in params]
        s = {
            "hf": _rec("hf", "module"),
            "hf.get": _rec("hf.get", params=sig),
            "hf.dl": _rec("hf.dl", "module"),
        }
        s |= {"hf.dl.get": _rec("hf.dl.get", params=sig)}
        for c in ("hf.Api", "hf.Client"):
            s |= {c: _rec(c, "class"), f"{c}.get": _rec(f"{c}.get", params=[_param("self"), *sig])}
        return ApiSnapshot("hf", version, ["hf"], s)

    dt = _dt(spec, release("1.0", "a", "old"), release("2.0", "a"))
    never = dt.explain_error("TypeError: get() got an unexpected keyword argument 'token'", {"hf": "2.0"})
    assert {f.issue for f in never.findings} == {"never_existed"} and "changed the same way" not in (
        never.note or ""
    )
    gone = dt.explain_error("TypeError: get() got an unexpected keyword argument 'old'", {"hf": "2.0"})
    assert "2 classes' `get` changed the same way (`Api` and `Client`)" in gone.note


# ---------------------------------------------------------------- what was passed (Q15, Q16)
def test_an_import_name_passed_as_the_package_names_the_distribution():
    spec = PackageSpec(name="scikit-learn", import_names=("sklearn",), tier="B")
    dt = _dt(spec, ApiSnapshot("scikit-learn", "1.0", ["sklearn"], {"sklearn": _rec("sklearn", "module")}))
    for asked in ("sklearn", "SKLEARN"):
        got = dt.check_symbols(asked, "1.0", [SymbolQuery(path="sklearn.x")])
        assert got.note == (
            'sklearn is the import name of scikit-learn; call again with package="scikit-learn".'
        )
    assert "isn't in DepTime's coverage" in dt.check_symbols("nope", "1.0", []).note.replace(
        "is not", "isn't"
    )


def test_conda_list_output_is_read():
    text = (
        "# packages in environment at /opt/conda/envs/x:\n#\n# Name                    Version      Build  Channel\n"
        "python                    3.11.5       hb885b13_0\npydantic                  1.10.12      py311h  conda-forge\n"
    )
    assert parse_installed(None, text) == {"python": "3.11.5", "pydantic": "1.10.12"}
    assert parse_installed(None, "pydantic 1.10.12 is what I have here\nPackage    Version\n") == {}


def test_a_version_that_isnt_one_isnt_called_older(dt):
    (f, *_) = dt.explain_error(
        "ImportError: cannot import name 'NewThing' from 'httpx'", {"httpx": "banana"}
    ).findings
    assert "installed_version_unknown" in f.confidence_factors
    assert "older than" not in f.explanation


def test_an_error_before_the_part_that_is_read_says_the_text_was_cut(dt):
    text = "ImportError: cannot import name 'OldThing' from 'httpx'\n" + "a line of log\n" * 3000
    got = dt.explain_error(text, {"httpx": "0.28.1"})
    assert got.findings == [] and "only the last 20,000 characters" in got.note
    assert "characters" not in dt.explain_error("nothing here").note


def test_a_whole_pip_freeze_leaves_out_packages_it_doesnt_list():
    """The project's own `Config` isn't pinecone's when pinecone isn't installed."""
    spec = PackageSpec(name="pine", import_names=("pine",), tier="B")
    has = {"pine": _rec("pine", "module"), "pine.Config": _rec("pine.Config", "class")}
    dt = _dt(
        spec,
        ApiSnapshot("pine", "1.0", ["pine"], has | {"pine.Config.key": _rec("pine.Config.key", "attribute")}),
        ApiSnapshot("pine", "2.0", ["pine"], has),
    )
    error = "AttributeError: 'Config' object has no attribute 'key'"
    assert [f.package for f in dt.explain_error(error).findings] == ["pine"]
    assert dt.explain_error(error, None, "httpx==0.27.0\n").findings == []
    assert dt.explain_error(error, None, "pine==2.0\n").findings[0].issue == "symbol_removed"


# ---------------------------------------------------------------- internal import names (I8)
def test_a_path_under_an_internal_import_name_is_that_path():
    """`_pytest.config.Config` was looked up as `pytest._pytest.config.Config`."""
    spec = PackageSpec(name="pt", import_names=("pt",), tier="B", internal_names=("_pt",))
    snap = ApiSnapshot("pt", "1.0", ["pt"], {"pt": _rec("pt", "module")})
    snap.internal["_pt.Config"] = _rec("_pt.Config", "class")
    dt = _dt(spec, snap)
    (got,) = dt.check_symbols("pt", "1.0", [SymbolQuery(path="_pt.Config")]).results
    assert (got.path, got.status) == ("_pt.Config", "present") and "not public" in got.hint
    assert dt.symbol_history("pt", "_pt.Config").path == "_pt.Config"
