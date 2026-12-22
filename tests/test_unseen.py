"""Names a release has that the index can't see: "can't tell", never "gone" or "never seen" (DT-CORE-102).

The index holds what a static reading of the wheel finds. A name bound while the code runs, a module extraction leaves
out and a module another distribution installs are all missing from it without being missing from the package."""

import pytest
from packaging.specifiers import SpecifierSet

from deptime.config import Coverage, PackageSpec, UnseenRule, load_coverage
from deptime.index.store import IndexStore
from deptime.ingest.snapshot import ApiSnapshot, ClassRecord, SymbolRecord
from deptime.models import DependencyChange, SymbolQuery
from deptime.query import DepTime
from deptime.upgrade import check_upgrade
from tests.test_query import POLICY, _format19_stores


def rec(path: str, kind: str = "function", canonical: str | None = None) -> SymbolRecord:
    return SymbolRecord(path, kind, canonical or path, [] if kind == "function" else None)


RULES = (
    UnseenRule(("rt.from_acme",), "rt binds it only when `acme` is installed", SpecifierSet(">=2")),
    UnseenRule(("rt.grpc",), "its names are made from a protobuf descriptor on import", SpecifierSet(">=2")),
    UnseenRule(("rt.JsonValue",), "it is bound under `if not TYPE_CHECKING`", SpecifierSet(">=2")),
    UnseenRule(("rt.fonts.LAYOUT_BASIC",), "the module's `__getattr__` serves it", SpecifierSet("<3")),
)


def runtime_dt(rules: tuple[UnseenRule, ...] = RULES) -> DepTime:
    """`rt` 1.0, 2.0 and 3.0. `from_acme` and what `grpc` holds are read statically in 1.0 only; `JsonValue` and
    `fonts.LAYOUT_BASIC` never are; `helper` really goes in 3.0. `rt.server` is a `namespace_skip` module."""
    spec = PackageSpec(
        name="rt", import_names=("rt",), tier="B", namespace_skip=("rt.server", "rt.bidi.v1"), unseen=rules
    )
    always = [
        rec(p, "module") for p in ("rt", "rt.grpc", "rt.fonts", "rt.server", "rt.server.auth", "rt.bidi")
    ]
    always += [rec("rt.server.run"), rec("rt.go")]
    static = [rec("rt.from_acme"), rec("rt.grpc.Point", "class"), rec("rt.server.old")]

    def snap(version: str, records: list[SymbolRecord]) -> ApiSnapshot:
        return ApiSnapshot("rt", version, ["rt"], {r.path: r for r in records})

    store = IndexStore.memory()
    helper = rec("rt.helper")
    store.rebuild_package(
        spec, [snap("1.0", [*always, helper, *static]), snap("2.0", [*always, helper]), snap("3.0", always)]
    )
    return DepTime(store, Coverage(POLICY, (spec,)))


def _ask(dt: DepTime, path: str, version: str):
    return dt.check_symbols(path.split(".")[0], version, [SymbolQuery(path=path)]).results[0]


def _error(dt: DepTime, message: str, version: str):
    return dt.explain_error(message, {"rt": version}).findings[0]


def _verdict(dt: DepTime, code: str, frm: str, to: str, package: str = "rt"):
    change = DependencyChange(package=package, from_version=frm, to_version=to)
    return check_upgrade(dt, "proj", {"a.py": code}, [change]).checked[0]


# ---------------------------------------------------------------- names listed in coverage.toml (I2, I3, Q10)
def test_a_listed_name_is_unknown_where_the_index_has_no_row_for_it():
    dt = runtime_dt()
    # In 1.0 the index has it: the row answers.
    assert _ask(dt, "rt.from_acme", "1.0").status == "present"
    for version in ("2.0", "3.0"):
        got = _ask(dt, "rt.from_acme", version)
        assert got.status == "unknown" and "rt binds it only when `acme` is installed" in got.hint
    # A listed module: anything under it.
    assert _ask(dt, "rt.grpc.Point", "1.0").status == "present"
    below = _ask(dt, "rt.grpc.Point", "3.0")
    assert below.status == "unknown" and "protobuf descriptor" in below.hint and "`rt.grpc`" in below.hint
    # One the index never has.
    assert _ask(dt, "rt.JsonValue", "2.0").status == "unknown"
    # A name that isn't listed really went, and one no release has is still missing.
    assert _ask(dt, "rt.helper", "3.0").status == "missing"
    assert _ask(dt, "rt.nothing", "3.0").status == "missing"
    # Nothing listed: as the index reads it.
    assert _ask(runtime_dt(()), "rt.from_acme", "2.0").status == "missing"


def test_outside_its_releases_a_listed_name_is_missing_but_not_never_seen():
    dt = runtime_dt()
    early = _ask(dt, "rt.JsonValue", "1.0")
    assert early.status == "missing" and "never seen" not in early.hint and "2.0..3.0" in early.hint
    gone = _ask(dt, "rt.fonts.LAYOUT_BASIC", "3.0")
    assert gone.status == "missing" and "never seen" not in gone.hint and "1.0..2.0" in gone.hint


def test_working_code_that_uses_a_name_bound_at_run_time_passes_the_update():
    """instructor 1.15.1 to 1.18.0 with `from_anthropic`: the check exited 1 on code that works."""
    code = "import rt\nrt.from_acme(1)\nrt.grpc.Point()\nrt.helper()\n"
    got = _verdict(dt := runtime_dt(), code, "1.0", "2.0")
    assert got.breaks == []
    assert {(n.path, n.status) for n in got.notices} == {
        ("rt.from_acme", "unknown"),
        ("rt.grpc.Point", "unknown"),
    }
    # A real removal beside them is still a break, and so is a served name the new release stops serving
    # (pillow 9.5 to 10.0 with `ImageFont.LAYOUT_BASIC` exited 0).
    assert [b.path for b in _verdict(dt, code, "2.0", "3.0").breaks] == ["rt.helper"]
    fonts = "from rt.fonts import LAYOUT_BASIC\n"
    (b,) = _verdict(dt, fonts, "2.0", "3.0").breaks
    assert b.path == "rt.fonts.LAYOUT_BASIC"


def test_an_error_about_a_listed_name_says_why_not_that_it_went():
    dt = runtime_dt()
    f = _error(dt, "ImportError: cannot import name 'from_acme' from 'rt' (/app/rt/__init__.py)", "3.0")
    assert (f.issue, f.confidence, f.pin_to_restore) == ("present_in_installed_version", "low", None)
    assert "rt binds it only when `acme` is installed" in f.explanation
    # Below a listed module the index can't tell when, or whether, it went.
    f = _error(dt, "ImportError: cannot import name 'Point' from 'rt.grpc' (/app/rt/grpc.py)", "3.0")
    assert (f.issue, f.confidence, f.pin_to_restore) == ("symbol_removed", "low", None)
    assert f.first_version_without is None and "can't tell" in f.explanation
    f = _error(dt, "ImportError: cannot import name 'Nope' from 'rt.grpc' (/app/rt/grpc.py)", "3.0")
    assert (f.issue, f.confidence) == ("never_existed", "low")
    assert "can't tell" in f.explanation and "misremembered" not in f.explanation


def test_an_error_about_a_listed_name_outside_its_releases_gets_the_right_boundary():
    dt = runtime_dt()
    f = _error(dt, "ImportError: cannot import name 'JsonValue' from 'rt' (/app/rt/__init__.py)", "1.0")
    assert (f.issue, f.last_version_without, f.first_version_with) == ("symbol_not_yet_added", "1.0", "2.0")
    f = _error(dt, "AttributeError: module 'rt.fonts' has no attribute 'LAYOUT_BASIC'", "3.0")
    assert (f.issue, f.last_version_with, f.first_version_without, f.pin_to_restore) == (
        "symbol_removed",
        "2.0",
        "3.0",
        "rt<=2.0",
    )


def test_diff_versions_moves_a_listed_name_from_removed_to_cant_tell():
    dt = runtime_dt()
    # Unfiltered: no `removed` event for what the listed names cover, and the note says so.
    res = dt.diff_versions("rt", "1.0", "2.0")
    assert [e.path for e in res.events if e.kind == "removed"] == ["rt.server.old"]
    assert "rt.from_acme" in res.note and "rt.grpc" in res.note
    res = dt.diff_versions("rt", "1.0", "2.0", used_symbols=["rt.from_acme", "rt.grpc.Point", "rt.go"])
    assert res.events == [] and [u.path for u in res.unchecked_uses] == ["rt.from_acme", "rt.grpc.Point"]


def test_symbol_history_explains_a_listed_name():
    dt = runtime_dt()
    h = dt.symbol_history("rt", "rt.JsonValue")
    assert h.ever_seen and "may not exist" not in h.note and "if not TYPE_CHECKING" in h.note
    h = dt.symbol_history("rt", "rt.from_acme")
    assert (h.ever_seen, h.last_seen) == (True, "1.0") and "only when `acme` is installed" in h.note
    # A name no release has still reads as one that may not exist.
    h = dt.symbol_history("rt", "rt.nothing")
    assert not h.ever_seen and "it may not exist" in h.note


# ---------------------------------------------------------------- modules extraction leaves out (I5, I7)
def test_a_module_named_like_a_test_is_unknown():
    """aiohttp's `test_utils` is public API; extraction skips every module named like a test."""
    dt = runtime_dt()
    for path in ("rt.test_utils", "rt.test_utils.Client", "rt.server.tests.helpers"):
        got = _ask(dt, path, "3.0")
        assert got.status == "unknown" and "named like tests" in got.hint, path
    f = _error(dt, "ModuleNotFoundError: No module named 'rt.test_utils'", "3.0")
    assert (f.issue, f.confidence) == ("never_existed", "low") and "misremembered" not in f.explanation
    # `testing` isn't skipped, and a class's own method isn't a module.
    assert _ask(dt, "rt.testing", "3.0").status == "missing"


def test_a_folder_left_out_on_purpose_is_unknown():
    """litellm.proxy and selenium's devtools: folders below them without `__init__.py` aren't indexed."""
    dt = runtime_dt()
    for path in ("rt.server.guards.check", "rt.bidi.v1.page", "rt.bidi.v1"):
        got = _ask(dt, path, "3.0")
        assert got.status == "unknown" and "leaves" in got.hint, path
    # What the index does have there answers, and a name it had there really went.
    assert _ask(dt, "rt.server.run", "3.0").status == "present"
    assert _ask(dt, "rt.server.old", "2.0").status == "missing"
    f = _error(dt, "ModuleNotFoundError: No module named 'rt.server.guards'", "3.0")
    assert f.confidence == "low" and "misremembered" not in f.explanation


# ---------------------------------------------------------------- the shipped list
def test_the_shipped_list_names_what_the_audit_found():
    cov = load_coverage()

    def listed(package: str, path: str, version: str) -> bool:
        return cov.get(package).unseen_name(path, version) is not None

    for package, path, inside, outside in (
        ("instructor", "instructor.from_anthropic", "1.18.0", "1.15.1"),
        ("instructor", "instructor.from_azure", "1.18.0", "1.17.0"),
        ("dspy", "dspy.cache", "3.4.0", "3.3.1"),
        ("qdrant-client", "qdrant_client.grpc.PointStruct", "1.21.0", "1.15.1"),
        ("pydantic", "pydantic.JsonValue", "2.5.0", "2.4.2"),
        ("pillow", "PIL.ImageFont.LAYOUT_BASIC", "9.5.0", "10.0.0"),
        ("chromadb", "chromadb.utils.embedding_functions.OpenAIEmbeddingFunction", "0.6.3", "1.0.0"),
        ("langgraph", "langgraph.checkpoint.sqlite", "0.2.0", "0.1.19"),
    ):
        assert listed(package, path, inside) and not listed(package, path, outside), path
    assert listed("scikit-learn", "sklearn.model_selection.HalvingGridSearchCV", "1.10.0")
    # Really gone from the new releases: 10 labelled breaks (audit, judge.md).
    assert not listed("instructor", "instructor.from_openai", "1.18.0")
    assert not listed("instructor", "instructor.from_litellm", "1.18.0")
    # Every listed path is under one of its package's import names.
    for spec in cov.packages:
        for rule in spec.unseen:
            for name in rule.names:
                assert any(name.startswith(root + ".") for root in spec.import_names), name


def test_a_malformed_rule_is_refused(tmp_path):
    cov = tmp_path / "coverage.toml"
    head = '[[package]]\nname = "rt"\n[[package.unseen]]\n'
    cov.write_text(f'{head}names = ["rt.x"]\nwhy = "served"\nversions = ">=2"\n')
    assert load_coverage(cov).get("rt").unseen_name("rt.x.y", "2.1")[0] == "rt.x"
    assert load_coverage(cov).get("rt").unseen_name("rt.xy", "2.1") is None
    for body in ('names = ["rt.x"]\n', 'names = []\nwhy = "x"\n', 'names = ["rt.*"]\nwhy = "x"\n'):
        cov.write_text(head + body)
        with pytest.raises(ValueError, match="unseen rule"):
            load_coverage(cov)


# ---------------------------------------------------------------- companion distributions (Q1)
def companion_dt() -> DepTime:
    """`ng` 0.1 has its own `ng.checkpoint` (with `sqlite`) and `ng.prebuilt`; 0.2 on is a namespace package that
    requires ng-checkpoint. ng-checkpoint-sqlite, which nothing requires, installs `ng.checkpoint.sqlite`. 0.0.9 alone
    has `ng.prebuilt.early`."""
    rules = (
        UnseenRule(("ng.checkpoint",), install="ng-checkpoint", versions=SpecifierSet(">=0.2")),
        UnseenRule(
            ("ng.checkpoint.sqlite", "ng.checkpoint.postgres"),
            install="ng-checkpoint-sqlite",
            versions=SpecifierSet(">=0.2"),
        ),
    )
    spec = PackageSpec(name="ng", import_names=("ng",), tier="B", unseen=rules)
    old = [
        rec(p, "module") for p in ("ng", "ng.graph", "ng.prebuilt", "ng.checkpoint", "ng.checkpoint.sqlite")
    ]
    old += [rec("ng.checkpoint.sqlite.Saver", "class"), rec("ng.graph.gone")]

    def snap(version: str, records: list[SymbolRecord], requires: list[str]) -> ApiSnapshot:
        symbols = {r.path: r for r in records}
        return ApiSnapshot("ng", version, ["ng"], symbols, requires=requires, namespaces=["ng"])

    store = IndexStore.memory()
    first = snap("0.0.9", [*old, rec("ng.prebuilt.early")], [])
    store.rebuild_package(spec, [first, snap("0.1", old, []), snap("0.2", old[:2], ["ng-checkpoint>=1"])])
    return DepTime(store, Coverage(POLICY, (spec,)))


def test_a_module_a_companion_installs_isnt_blamed_on_the_package():
    """`No module named 'langgraph.checkpoint.sqlite'` answered `high`, "pin langgraph<=0.1.19"; the fix is installing
    langgraph-checkpoint-sqlite. The removal and its boundary are true, so they stay."""
    dt = companion_dt()
    f = dt.explain_error(
        "ModuleNotFoundError: No module named 'ng.checkpoint.sqlite'", {"ng": "0.2"}
    ).findings[0]
    assert (f.issue, f.last_version_with, f.first_version_without) == ("module_removed", "0.1", "0.2")
    assert (f.confidence, f.pin_to_restore) == ("medium", None)
    assert "install `ng-checkpoint-sqlite`" in f.explanation
    # A name the module had, asked of the module: the same.
    tb = "ImportError: cannot import name 'Saver' from 'ng.checkpoint.sqlite' (unknown location)"
    f = dt.explain_error(tb, {"ng": "0.2"}).findings[0]
    assert f.pin_to_restore is None and "`ng-checkpoint-sqlite`" in f.explanation
    # Never the package's own: no "may be misremembered".
    f = dt.explain_error(
        "ModuleNotFoundError: No module named 'ng.checkpoint.postgres'", {"ng": "0.2"}
    ).findings[0]
    assert (f.issue, f.confidence) == ("never_existed", "low")
    assert "install `ng-checkpoint-sqlite`" in f.explanation and "misremembered" not in f.explanation
    # Not listed, but the release requires a distribution that can install into the namespace: named, no pin.
    f = dt.explain_error("ModuleNotFoundError: No module named 'ng.prebuilt'", {"ng": "0.2"}).findings[0]
    assert (f.issue, f.confidence, f.pin_to_restore) == ("module_removed", "medium", None)
    assert "ng-checkpoint" in f.explanation
    # The package's own name that went is still its own.
    f = dt.explain_error("ImportError: cannot import name 'gone' from 'ng.graph'", {"ng": "0.2"}).findings[0]
    assert (f.issue, f.confidence, f.pin_to_restore) == ("symbol_removed", "high", "ng<=0.1")


def test_a_name_dropped_before_its_module_moved_really_went():
    """langgraph dropped `prebuilt.create_agent_executor` in 0.1, long before 0.3 moved `langgraph.prebuilt` out."""
    dt = companion_dt()
    assert _ask(dt, "ng.prebuilt.early", "0.2").status == "missing"
    f = dt.explain_error(
        "ImportError: cannot import name 'early' from 'ng.prebuilt'", {"ng": "0.2"}
    ).findings[0]
    assert (f.issue, f.confidence, f.pin_to_restore) == ("symbol_removed", "high", "ng<=0.0.9")
    res = dt.diff_versions(
        "ng", "0.0.9", "0.2", used_symbols=["ng.prebuilt.early", "ng.checkpoint.sqlite.Saver"]
    )
    assert [(e.kind, e.path) for e in res.events] == [("removed", "ng.prebuilt.early")]


def test_check_symbols_names_the_companion_to_install():
    got = _ask(companion_dt(), "ng.checkpoint.sqlite.Saver", "0.2")
    assert got.status == "unknown" and "`ng-checkpoint-sqlite`" in got.hint
    assert "`ng-checkpoint`" in _ask(companion_dt(), "ng.checkpoint.base", "0.2").hint


# ---------------------------------------------------------------- a prefix that isn't public API (Q2)
def test_a_name_on_an_object_that_isnt_public_is_unknown_not_never_seen():
    """`openai.chat.completions.create`, the module-level client of openai's own README."""
    spec = PackageSpec(name="oa", import_names=("oa",), tier="B")
    snap = ApiSnapshot(
        "oa",
        "1.0",
        ["oa"],
        {"oa": rec("oa", "module")},
        internal={
            r.path: r
            for r in (
                rec("oa.chat", "attribute", "oa._module_client.chat"),
                rec("oa._base", "module"),
                rec("oa._base.Client", "class"),
            )
        },
    )
    store = IndexStore.memory()
    store.rebuild_package(spec, [snap])
    dt = DepTime(store, Coverage(POLICY, (spec,)))
    got = _ask(dt, "oa.chat.completions.create", "1.0")
    assert got.status == "unknown" and "`oa._module_client.chat`" in got.hint
    assert dt.diff_versions("oa", "1.0", "1.0", used_symbols=["oa.chat.completions.create"]).never_seen == []
    # A private module or class lists its names.
    assert _ask(dt, "oa._base.nothing", "1.0").status == "missing"
    # A name in the module itself that no release has.
    assert _ask(dt, "oa.nothing.create", "1.0").status == "missing"


# ---------------------------------------------------------------- history and errors about inherited names (Q3)
def test_symbol_history_reads_an_inherited_name_as_check_symbols_does():
    """`fastapi.FastAPI.mount` is starlette's: history said it "may not exist"."""
    dt = _format19_stores()
    h = dt.symbol_history("web", "web.App.mount")
    assert h.ever_seen and h.present_in_latest and h.events == []
    assert "inherited from `base_dist.core.Base`" in h.note and "may not exist" not in h.note
    h = dt.symbol_history("web", "web.Far.anything")
    assert not h.ever_seen and "`faraway.Thing`" in h.note and "may not exist" not in h.note
    h = dt.symbol_history("web", "web.Plain.nothing")
    assert not h.ever_seen and "it may not exist" in h.note


def _own_mount_then_inherited() -> DepTime:
    """`web` 1.0's `App` has its own `mount`; from 2.0 it only inherits base-dist's. `Far` drops its own `send`.
    `Agent` loses `from_tools` and gets a new base the index can't read."""
    dt = _format19_stores()
    web = dt.coverage.packages[0]
    first, second = dt.store.snapshot_at(web, "1.0"), dt.store.snapshot_at(web, "1.0")
    first.classes["web.App"].members["mount"] = rec("web.App.mount")
    first.classes["web.Far"].members["send"] = rec("web.Far.send")
    first.classes["web.Plain"].members["stop"] = rec("web.Plain.stop")
    agent = SymbolRecord("web.Agent", "class", "web.Agent")
    first.symbols["web.Agent"] = second.symbols["web.Agent"] = agent
    first.classes["web.Agent"] = ClassRecord(
        "web.Agent", [], {"from_tools": rec("web.Agent.from_tools")}, external=["elsewhere.Mixin"]
    )
    second.classes["web.Agent"] = ClassRecord("web.Agent", [], external=["faraway.Flow"])
    second.version = "2.0"
    dt.store.rebuild_package(web, [first, second])
    return dt


def test_a_member_still_inherited_after_the_class_dropped_its_own():
    """`sqlmodel.Session.get` read "last seen 0.0.11"; sqlalchemy's is still there."""
    dt = _own_mount_then_inherited()
    h = dt.symbol_history("web", "web.App.mount")
    assert (h.first_seen, h.last_seen, h.present_in_latest) == ("1.0", "1.0", True)
    assert "inherited from `base_dist.core.Base`" in h.note
    f = dt.explain_error("AttributeError: 'App' object has no attribute 'mount'", {"web": "2.0"}).findings[0]
    assert (f.issue, f.confidence, f.pin_to_restore) == ("present_in_installed_version", "low", None)
    assert "inherited from `base_dist.core.Base`" in f.explanation
    # A base DepTime can't read doesn't excuse a removal the error itself shows.
    f = dt.explain_error("AttributeError: 'Far' object has no attribute 'send'", {"web": "2.0"}).findings[0]
    assert (f.issue, f.last_version_with, f.pin_to_restore) == ("symbol_removed", "1.0", "web<=1.0")


def test_an_error_about_a_name_the_index_cant_list_isnt_called_misremembered():
    dt = _format19_stores()
    f = dt.explain_error("AttributeError: 'Far' object has no attribute 'send'", {"web": "1.0"}).findings[0]
    assert (f.issue, f.confidence) == ("never_existed", "low")
    assert "`faraway.Thing`" in f.explanation and "misremembered" not in f.explanation
    f = dt.explain_error("AttributeError: 'Plain' object has no attribute 'send'", {"web": "1.0"}).findings[0]
    assert (f.issue, f.confidence) == ("never_existed", "medium") and "misremembered" in f.explanation


# ---------------------------------------------------------------- diff_versions on a used class (Q7)
def test_diff_versions_reads_a_used_classs_members_as_inherited():
    """starlette 1.7's `TestClient` dropped its own `get`, `post`, ...; httpx's `Client` still has them."""
    dt = _own_mount_then_inherited()
    res = dt.diff_versions("web", "1.0", "2.0", used_symbols=["web.App", "web.Far", "web.Plain"])
    assert [(e.kind, e.path) for e in res.events] == [("removed", "web.Plain.stop")]
    # The covered base has `mount`: nothing to say. `faraway` can't be read: listed as can't tell.
    assert [(u.path, u.unknown_in) for u in res.unchecked_uses] == [("web.Far.send", ["2.0"])]
    assert "`web.Far.send`" in res.note
    # A class rewritten on a base it didn't have (llama-index-core's `ReActAgent`) really lost its own member.
    res = dt.diff_versions("web", "1.0", "2.0", used_symbols=["web.Agent.from_tools"])
    assert [(e.kind, e.path) for e in res.events] == [("removed", "web.Agent.from_tools")]
    # Unfiltered, the class's own member did go.
    assert {e.path for e in dt.diff_versions("web", "1.0", "2.0").events} >= {"web.App.mount", "web.Far.send"}


def test_diff_versions_keeps_a_removal_when_the_base_goes_too():
    """The class drops its own `mount`, and a release later the base that still had it."""
    dt = _own_mount_then_inherited()
    web = dt.coverage.packages[0]
    snaps = [dt.store.snapshot_at(web, v) for v in ("1.0", "2.0", "2.0")]
    snaps[2].version = "3.0"
    for cls in ("web.App", "web.Far"):
        snaps[2].classes[cls] = ClassRecord(cls, [])
    dt.store.rebuild_package(web, snaps)
    assert _ask(dt, "web.App.mount", "3.0").status == "missing"
    res = dt.diff_versions("web", "1.0", "3.0", used_symbols=["web.App", "web.Far"])
    assert {(e.kind, e.path) for e in res.events} >= {
        ("removed", "web.App.mount"),
        ("removed", "web.Far.send"),
    }
    assert res.unchecked_uses == []


# ---------------------------------------------------------------- errors about a builtin's own type (Q8)
def test_a_builtin_types_error_isnt_matched_to_an_attribute_named_like_it():
    """`'str' object has no attribute 'decode'` with pandas installed answered "pandas.Index.str.decode does not exist in
    any indexed release", though it does, and the error is about a plain string."""
    spec = PackageSpec(name="fr", import_names=("fr",), tier="B")
    symbols = [
        rec("fr", "module"),
        rec("fr.Series", "class"),
        rec("fr.Series.str", "attribute"),
        rec("fr.Series.str.lower"),
        rec("fr.types", "module"),
        rec("fr.types.list", "class"),
    ]
    store = IndexStore.memory()
    store.rebuild_package(spec, [ApiSnapshot("fr", "1.0", ["fr"], {r.path: r for r in symbols})])
    dt = DepTime(store, Coverage(POLICY, (spec,)))
    for attr in ("decode", "lower"):
        res = dt.explain_error(f"AttributeError: 'str' object has no attribute '{attr}'", {"fr": "1.0"})
        assert res.findings == [], attr
    # A class the library really names like a builtin is still read.
    res = dt.explain_error("AttributeError: 'list' object has no attribute 'push'", {"fr": "1.0"})
    assert [f.symbol for f in res.findings] == ["fr.types.list.push"]
