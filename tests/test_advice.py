"""What an answer tells the reader to do about a missing name: use something the release has (DT-CORE-105), and know
when the name came (DT-CORE-106) or came back (DT-CORE-107)."""

import pytest

from deptime.config import Coverage, PackageSpec
from deptime.index.store import IndexStore
from deptime.ingest.curated import CuratedHint
from deptime.ingest.snapshot import ApiSnapshot, SymbolRecord
from deptime.models import DependencyChange, SymbolQuery
from deptime.query import DepTime
from deptime.site import Migration, Range, build
from deptime.upgrade import check_upgrade, to_markdown
from tests.test_query import POLICY, _param

SPEC = PackageSpec(name="ad", import_names=("ad",), tier="B")
URL = "https://example.org/ad"
# `ad.Agent`'s guide says `create`, which 3.0 took out too. `ad.Chain`'s says `run`, gone in 3.0, and its own warning
# named `flow`, less surely. `back` was out for 2.0 only.
RELEASES = {
    "1.0": ["Agent", "Chain", "create", "run", "flow", "back", "mod"],
    "2.0": ["create", "run", "flow", "mod"],
    "2.1": ["create", "run", "flow", "mod", "back"],
    "3.0": ["flow", "back", "late", "mod", "mod.fresh"],
}
HINTS = [
    CuratedHint("ad", "ad.Agent", "ad.create", "`Agent` is replaced by `create`.", URL),
    CuratedHint("ad", "ad.Chain", "ad.run", "`Chain` is replaced by `run`.", URL),
]


def _release(version: str, names: list[str]) -> ApiSnapshot:
    symbols = {"ad": SymbolRecord("ad", "module", "ad")}
    for n in names:
        kind = "module" if n == "mod" else "function"
        said = "Chain is old, use flow" if n == "Chain" else None
        symbols[f"ad.{n}"] = SymbolRecord(f"ad.{n}", kind, f"ad.{n}", None if kind == "module" else [], said)
    return ApiSnapshot("ad", version, ["ad"], symbols)


@pytest.fixture(scope="module")
def ad() -> DepTime:
    store = IndexStore.memory()
    store.rebuild_package(SPEC, [_release(v, names) for v, names in RELEASES.items()], curated=HINTS)
    return DepTime(store, Coverage(POLICY, (SPEC,)))


def _why(ad: DepTime, name: str, installed: str | None, module: str = "ad"):
    message = f"ImportError: cannot import name '{name}' from '{module}'"
    return ad.explain_error(message, {"ad": installed} if installed else None).findings[0]


def _check(ad: DepTime, path: str, version: str):
    return ad.check_symbols("ad", version, [SymbolQuery(path=path)]).results[0]


# ---------------------------------------------------------------- a replacement that is gone too (Q4 = K3 = I6)
def test_a_replacement_the_release_has_is_still_what_to_use(ad):
    f = _why(ad, "Agent", "2.0")
    assert "Use ad.create instead." in f.explanation and f.replacements[0].confidence == 0.9
    assert _check(ad, "ad.Agent", "2.0").hint.endswith("; try ad.create")


def test_a_replacement_the_release_lacks_too_is_not_advice(ad):
    """langchain 1.x: `ConversationalAgent` said "Use langchain.agents.create_react_agent instead", gone in 1.0."""
    f = _why(ad, "Agent", "3.0")
    assert "Use ad.create" not in f.explanation
    assert "ad.create replaced it, but ad 3.0 doesn't have that either" in f.explanation
    (r,) = f.replacements
    assert r.target == "ad.create" and r.confidence == 0.5 and f.fix is None
    assert r.evidence.startswith("ad 3.0 doesn't have it either: ") and "`Agent` is replaced" in r.evidence
    hint = _check(ad, "ad.Agent", "3.0").hint
    assert "; try " not in hint and "ad.create replaced it, but is gone from 3.0 too" in hint


def test_a_less_sure_replacement_the_release_has_comes_first(ad):
    """mistralai 3.12: "Use mistralai.Mistral instead", gone since 2.0, with `mistralai.client.Mistral` further down."""
    f = _why(ad, "Chain", "3.0")
    assert [r.target for r in f.replacements] == ["ad.flow", "ad.run"]
    assert (
        "ad.run replaced it, but ad 3.0 doesn't have that either; ad.flow may be what to use there"
        in f.explanation
    )
    assert _check(ad, "ad.Chain", "3.0").hint.endswith("; try ad.flow")
    assert _why(ad, "Chain", "2.0").replacements[0].target == "ad.run"


def test_the_upgrade_report_doesnt_say_to_try_a_name_that_is_gone(ad):
    code = {"a.py": "from ad import Agent, Chain\nAgent()\nChain()\n"}
    result = check_upgrade(
        ad, "p", code, [DependencyChange(package="ad", from_version="1.0", to_version="3.0")]
    )
    report = to_markdown(result)
    assert {b.path for b in result.checked[0].breaks} == {"ad.Agent", "ad.Chain"}
    assert "ry `ad.create`" not in report and "try ad.create" not in report
    assert "`ad.create` replaced it, but is gone too" in report
    assert "Try `ad.flow`" in report and "try ad.flow" in report


def test_a_rename_map_lists_only_replacements_its_new_release_has(ad, tmp_path):
    for new, there in (("2.0", True), ("3.0", False)):
        migration = Migration("ad", "ad", (Range("ad", "1.0", new),))
        build(ad, tmp_path / new, (migration,))
        page = (tmp_path / new / "ad.html").read_text(encoding="utf-8").replace("<wbr>", "")
        assert ("<code>ad.Agent</code></td><td><code>ad.create</code>" in page) is there
        assert "<code>ad.Agent</code>" in page  # listed as removed instead


# ---------------------------------------------------------------- versions before the index, or none given (Q6)
@pytest.mark.parametrize("installed", ["0.9", None])
def test_a_name_added_later_is_reported_as_added_when_the_version_isnt_indexed(ad, installed):
    """pydantic 1.9.2's missing `field_validator` read "exists in pydantic 2.14.4; likely another cause"."""
    f = _why(ad, "late", installed)
    assert (f.issue, f.first_version_with, f.last_version_without) == ("symbol_not_yet_added", "3.0", "2.1")
    assert f.confidence == "low" and f.pin_to_restore == "ad>=3.0"
    assert "ad.late was added in ad 3.0" in f.explanation


@pytest.mark.parametrize("installed", ["0.9", None])
def test_an_argument_added_later_is_reported_as_added_when_the_version_isnt_indexed(installed):
    def release(version: str, *params: str) -> ApiSnapshot:
        f = SymbolRecord("ar.f", "function", "ar.f", [_param(p) for p in params])
        return ApiSnapshot("ar", version, ["ar"], {"ar": SymbolRecord("ar", "module", "ar"), "ar.f": f})

    spec = PackageSpec(name="ar", import_names=("ar",), tier="B")
    store = IndexStore.memory()
    store.rebuild_package(spec, [release("1.0", "x"), release("2.0", "x", "new")])
    dt = DepTime(store, Coverage(POLICY, (spec,)))
    tb = "TypeError: f() got an unexpected keyword argument 'new'"
    (f,) = dt.explain_error(tb, {"ar": installed} if installed else {}, pip_freeze="ar").findings
    assert (f.issue, f.first_version_with, f.confidence) == ("param_not_yet_added", "2.0", "low")


def test_a_name_there_from_the_first_indexed_release_keeps_its_answer(ad):
    for installed in ("0.9", None):
        f = _why(ad, "flow", installed)
        assert (f.issue, f.confidence) == ("present_in_installed_version", "low")
    assert _why(ad, "late", "3.0").issue == "present_in_installed_version"
    assert _why(ad, "late", "2.0").issue == "symbol_not_yet_added"


# ---------------------------------------------------------------- names that came back (Q9)
def test_a_name_that_came_back_says_so_and_offers_the_upgrade(ad):
    """gradio 4.1.0's `Sketchpad`: "absent from 4.0.0 onward", though 4.5.0 brought it back."""
    f = _why(ad, "back", "2.0")
    assert (f.issue, f.last_version_with, f.first_version_without) == ("symbol_removed", "1.0", "2.0")
    assert "ad.back exists up to ad 1.0, is absent from 2.0, and is back in 2.1" in f.explanation
    assert "Upgrade to ad>=2.1, or pin ad<=1.0" in f.explanation
    assert f.pin_to_restore == "ad<=1.0"  # the constraint that restores the old API, as for any removal
    assert _check(ad, "ad.back", "2.0").hint == "seen in 1.0..1.0, and again from 2.1"
    assert _check(ad, "ad.back", "3.0").status == "present"


def test_a_name_gone_for_good_keeps_its_answer(ad):
    f = _why(ad, "run", "3.0")
    assert "is absent from 3.0 onward" in f.explanation
    assert (f.first_version_with, f.pin_to_restore) == (None, "ad<=2.1")
