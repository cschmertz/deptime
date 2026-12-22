"""`deptime check-upgrade`: what a dependency update breaks in a project's code (DT-CORE-58, DT-CORE-59).

Every Python file in the project is read with DepTime's own reader (`snippet.py`; never the benchmark's independent
`bench/holdout/uses.py`), never imported or run. For each covered package whose version changes, its uses are checked
with `check_symbols` at the new version, and flagged as the holdout scorer counts a flag (`bench/holdout/score.py`): a
name missing, a keyword not accepted, a required argument not passed, more arguments by position than it takes, or a
call to a callable that only raises. A flag the old version also shows isn't caused by the update, so it is listed
apart (`failing_before`), as are uses DepTime can't tell about (`unknown`), and neither fails the check. No model is
asked anything (ADR 0006): the answer is the index's.
"""

from __future__ import annotations

import os
import re
import warnings
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from deptime import programs, snippet
from deptime.ingest.replacements import gone_too, inverts
from deptime.models import (
    CheckSymbolsResult,
    DependencyChange,
    Finding,
    PackageUpgrade,
    SymbolCheck,
    SymbolQuery,
    UpgradeBreak,
    UpgradeCheckResult,
    UpgradeNotice,
    UseLocation,
)
from deptime.untrusted import MAX_CHARS, untrusted_text

MAX_FILE_BYTES = 2_000_000  # a larger .py file is generated data, not code someone maintains
MAX_UNREADABLE_LISTED = 20
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".tox",
    ".nox",
    "node_modules",
    "site-packages",
    "__pycache__",
    ".eggs",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}
# Left out unless git tracks the file (DT-CORE-109): then it is the project's own code, whatever its folder's name.
OUTPUT_DIRS = {".venv", "venv", ".env", "build", "dist"}


# ------------------------------------------------------------------------------------------------- reading the code
def project_files(root: Path) -> list[str]:
    """The project's Python files, relative to `root`: what git tracks or would track (so `.gitignore` applies), else
    a walk that leaves out virtual environments, build output and caches."""
    try:
        found = set()
        for tracked, which in ((True, ("--cached",)), (False, ("--others", "--exclude-standard"))):
            listed = programs.git(root, "ls-files", "-z", *which, "--", "*.py").decode("utf-8", "replace")
            found |= {
                f
                for f in listed.split("\0")
                if f and not _left_out(root, Path(f).parts[:-1], tracked) and (root / f).is_file()
            }
        return sorted(found)
    except OSError:
        pass
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        above = Path(dirpath).relative_to(root).parts
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and not _left_out(root, (*above, d), tracked=False)
        )
        for name in filenames:
            if name.endswith(".py"):
                found.append((Path(dirpath) / name).relative_to(root).as_posix())
    return sorted(found)


def _left_out(root: Path, folders: tuple[str, ...], tracked: bool) -> bool:
    """Whether a file under these folders of the project isn't its own code: an installed package, a cache, a virtual
    environment or build output."""
    for i, name in enumerate(folders):
        if name in SKIP_DIRS or (name in OUTPUT_DIRS and not tracked):
            return True
        if name == "build" and (nested := folders[i + 1 : i + 2]) and nested[0].startswith(("lib", "bdist.")):
            return True  # setuptools' copy of the code, when someone committed it
        if name in {"env", *OUTPUT_DIRS} and _is_environment(root.joinpath(*folders[: i + 1])):
            return True
    return False


@lru_cache(maxsize=1024)
def _is_environment(folder: Path) -> bool:
    return (folder / "pyvenv.cfg").is_file() or (folder / "conda-meta").is_dir()


def read_code(root: Path, files: Iterable[str]) -> dict[str, str]:
    """Each file's text, without a byte-order mark (DT-CORE-81). A file over MAX_FILE_BYTES, or one that can't be
    opened, is left out: pass the files that aren't in the result to `check_upgrade(unread=)` to count them."""
    code = {}
    for rel in files:
        path = root / rel
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            code[rel] = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
    return code


def uses_in(text: str, roots: tuple[str, ...], package: str | None = None) -> snippet.Uses | None:
    """A project file's uses, read whole; the warnings Python prints about other people's code (an invalid escape
    sequence) stay quiet."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return snippet.uses_in(text, roots, limit=None, package=package)


def own_modules(files: Iterable[str]) -> set[str]:
    """Top-level module names the project defines itself (`x.py`, `x/__init__.py`, `src/x/...`): an import of one is
    the project's own code, even when a covered package has the same name."""
    out = set()
    for rel in files:
        parts = rel.split("/")
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        if len(parts) == 1:
            out.add(parts[0].removesuffix(".py"))
        elif parts[-1] == "__init__.py" and len(parts) == 2:
            out.add(parts[0])
    return out


@dataclass
class _Read:
    """One package's uses across the project, each with the file it is in."""

    sites: list[tuple[str, snippet.Site]] = field(default_factory=list)
    files: set[str] = field(default_factory=set)
    stars: dict[str, list[UseLocation]] = field(default_factory=dict)  # module -> where `import *` reads it

    @property
    def uses(self) -> snippet.Uses:
        return snippet.Uses([site for _, site in self.sites])

    def merge(self, rel: str, found: snippet.Uses) -> None:
        self.sites += [(rel, site) for site in found.sites]
        for module, line in found.stars:
            self.stars.setdefault(module, []).append(UseLocation(file=rel, line=line))
        if found.sites:
            self.files.add(rel)


def _locations(sites: Iterable[tuple[str, snippet.Site]]) -> list[UseLocation]:
    lines = sorted({(rel, site.line) for rel, site in sites})
    return [UseLocation(file=rel, line=line) for rel, line in lines]


# ----------------------------------------------------------------------------------------------------- the check
def _flags(r: SymbolCheck, called: bool) -> list[tuple[str, str | None]]:
    """What check_symbols' answer flags, by `bench/holdout/score.py`'s rule: (kind, keyword)."""
    if r.status != "present" and r.status != "missing":
        return []
    if r.status == "missing":
        return [("missing", None)]
    out: list[tuple[str, str | None]] = [("rejected_kwarg", k) for k in r.rejected_kwargs]
    if r.missing_args:
        out.append(("missing_args", None))
    if called and r.raises:
        out.append(("raises", None))
    if called and r.max_positional is not None:
        out.append(("too_many_positional", None))
    return out


def _explain(kind: str, kwarg: str | None, r: SymbolCheck, at: str) -> str:
    if kind == "missing":
        return f"`{r.path}` is missing at {at}" + (f" ({r.hint})" if r.hint else "") + "."
    if kind == "rejected_kwarg":
        return f"`{r.path}` doesn't take the keyword `{kwarg}` at {at}."
    if kind == "missing_args":
        args = ", ".join(f"`{a}`" for a in r.missing_args)
        return f"`{r.path}` requires {args} at {at}, which these calls don't pass."
    if kind == "raises":
        return f"`{r.path}` does nothing but raise at {at}: {untrusted_text(r.raises)}"
    return (
        f"`{r.path}` {r.hint.rstrip('.')}."
        if r.hint
        else f"`{r.path}` takes fewer arguments by position at {at}."
    )


def _version(raw: str) -> Version | None:
    try:
        return Version(raw)
    except InvalidVersion:
        return None


def _alias(dt, name: str, change: DependencyChange):
    """The covered package whose code `name` installs with the same version numbers (`installed_as`: pydantic-ai is
    pydantic-ai-slim's code, DT-CORE-82), when both versions are in the range it names; else None."""
    spec = dt.coverage.installed_under(name)
    if spec is None:
        return None
    for req in spec.installed_as:
        if canonicalize_name(req.name) == name and all(
            req.specifier.contains(v, prereleases=True) for v in (change.from_version, change.to_version)
        ):
            return spec
    return None


def _not_indexed(dt, name: str, change: DependencyChange) -> str | None:
    """Why the index can't compare this update (DT-CORE-79), or None when it can. Answering for the nearest indexed
    release is how a release the policy leaves out is read, but when that is the old version's own release, the
    check would compare a release with itself and report "No breaks found" for an update nobody checked."""
    rows = dt.store.releases(name)
    to_row, to_exact = dt.store.resolve_version(name, change.to_version)
    if to_row is None:
        return (
            f"{name} {change.to_version} is older than the earliest indexed release, {rows[0]['version']}, so the"
            " update wasn't checked."
        )
    from_row, _ = dt.store.resolve_version(name, change.from_version)
    same = Version(change.from_version) == Version(change.to_version)
    if same or from_row is None or from_row["version"] != to_row["version"]:
        return None
    newest = rows[-1]["version"]
    if not to_exact and Version(change.to_version) > Version(newest):
        return (
            f"{name} {change.to_version} isn't in DepTime's index yet: the newest release there is {newest}, and the"
            " index is rebuilt twice a day, so run the check again later."
        )
    gone = change.from_version if to_exact else change.to_version
    return (
        f"{name} {gone} isn't indexed, and {change.from_version} and {change.to_version} are both answered for"
        f" {to_row['version']}, the nearest indexed release, so there was nothing to compare."
    )


def _partial(name: str, to: str, newest: str) -> str:
    return (
        f"So the check of {name} went as far as {newest}: a break {to} brings isn't seen until the index has it (it is"
        " rebuilt twice a day)."
    )


def check_upgrade(
    dt,  # deptime.query.DepTime
    project: str,
    code: dict[str, str],
    changes: list[DependencyChange],
    base: str | None = None,
    unread: Iterable[str] = (),
    pins_unread: Iterable[str] = (),
    unresolved: Iterable[str] = (),
    elsewhere: Callable[[DependencyChange, list[str]], dict[str, str]] | None = None,
) -> UpgradeCheckResult:
    """Check each change against the project's code (`code`: relative path -> source). `unread`: the project's Python
    files `read_code` left out (too large, or not opened), counted in `files_unreadable` (DT-CORE-81). `pins_unread`:
    the pin files that couldn't be read, with the reason (DT-CORE-80). `unresolved`: the changes that name no version
    (DT-CORE-101). `elsewhere`: the files of `code` that belong to another project than a change does, each with the
    pin file that says so (DT-CORE-100)."""
    result = UpgradeCheckResult(
        project=project, base=base, pins_unread=list(pins_unread), unresolved=list(unresolved)
    )
    unread = set(unread) - set(code)
    own = own_modules([*code, *unread])
    unreadable: set[str] = set()
    suppressed = 0
    changed = {canonicalize_name(c.package) for c in changes}
    for change in changes:
        name = canonicalize_name(change.package)
        if change.from_version is None or change.to_version is None:
            result.skipped.append(change)
            continue
        bad = next((v for v in (change.from_version, change.to_version) if _version(v) is None), None)
        if bad is not None:
            note = f"`{bad}` isn't a version, so there is no update to check."
            result.skipped.append(change.model_copy(update={"note": note}))
            continue
        spec, alias = dt.coverage.get(name), None
        if spec is None and (spec := _alias(dt, name, change)) is not None:
            if spec.name in changed:
                continue  # the same code, changing with it: checked under its own name
            alias = f"{name} {change.to_version} is read as {spec.name} {change.to_version}: {name} installs the same code."
        if spec is None or not dt._indexed(spec.name):
            result.not_covered.append(change)
            continue
        if (why := _not_indexed(dt, spec.name, change)) is not None:
            result.not_indexed.append(change.model_copy(update={"note": why}))
            continue
        roots = tuple(r for r in spec.import_names if r.split(".")[0] not in own)
        if not roots:
            result.checked.append(
                PackageUpgrade(
                    change=change,
                    resolved_version=None,
                    exact=False,
                    uses=0,
                    files=0,
                    note=f"The project defines its own `{spec.import_names[0].split('.')[0]}` module, so its imports"
                    f" of that name are its own code and nothing of {spec.name} was read.",
                )
            )
            continue
        read = _Read()
        others = elsewhere(change, list(code)) if elsewhere is not None else {}
        left: dict[str, int] = {}
        for rel, text in code.items():
            found = uses_in(text, roots, spec.name)
            if found is None:
                unreadable.add(rel)
            elif rel not in others:
                read.merge(rel, found)
            elif found.sites:
                left[others[rel]] = left.get(others[rel], 0) + 1
        upgrade, hidden = _check_package(dt, spec, change, read, alias)
        if left:
            upgrade.note = " ".join(x for x in (upgrade.note, _elsewhere(change.package, left)) if x)
        suppressed += hidden
        result.checked.append(upgrade)
    result.breaks = sum(len(p.breaks) for p in result.checked)
    result.files_read = len(code) - len(unreadable)
    result.files_unreadable = sorted(unreadable | unread)[:MAX_UNREADABLE_LISTED]
    result.suppressed = suppressed
    notes = []
    if unreadable:
        one = len(unreadable) == 1
        notes.append(
            f"{len(unreadable)} Python file{'' if one else 's'} didn't parse, or {'nests' if one else 'nest'} too"
            f" deeply to read, so nothing was read from {'it' if one else 'them'}."
        )
    if unread:
        notes.append(
            f"{len(unread)} Python file{' was' if len(unread) == 1 else 's were'}n't read: over"
            f" {MAX_FILE_BYTES:,} bytes, or couldn't be opened."
        )
    if suppressed:
        notes.append(
            f"{suppressed} break{'' if suppressed == 1 else 's'} or notice{'' if suppressed == 1 else 's'} left out by"
            " this project's suppressions (deptime.toml or pyproject.toml)."
        )
    result.note = " ".join(notes) or None
    return result


def _elsewhere(package: str, left: dict[str, int]) -> str:
    """The files that use `package` and weren't checked, by the pin file they follow."""
    n = sum(left.values())
    names = sorted(left)
    more = f" and {len(names) - MAX_LOCATIONS_SHOWN} more" if len(names) > MAX_LOCATIONS_SHOWN else ""
    return (
        f"{n} Python file{' was' if n == 1 else 's were'}n't checked against this update:"
        f" {', '.join(_code(f) for f in names[:MAX_LOCATIONS_SHOWN])}{more}"
        f" say{'s' if len(names) == 1 else ''} which {package} {'it uses' if n == 1 else 'they use'}, and"
        f" {'that' if len(names) == 1 else 'those'} didn't change with it."
    )


@dataclass
class _Asked:
    """One way the project uses a path (a call with these arguments, or the name alone) and what each version says."""

    call: snippet.Call | None
    sites: list[tuple[str, snippet.Site]]
    at_to: SymbolCheck
    at_from: SymbolCheck | None

    def before(self) -> set[tuple[str, str | None]]:
        return set(_flags(self.at_from, self.call is not None)) if self.at_from is not None else set()


@dataclass
class _Flagged:
    """The uses of a path that fail the same way: one break, or one notice when they failed before the update too."""

    kind: str
    kwarg: str | None
    check: SymbolCheck
    failed_before: bool
    sites: list[tuple[str, snippet.Site]] = field(default_factory=list)


def _flagged(asked: list[_Asked]) -> list[_Flagged]:
    """What fails at the new version, each use judged by itself (DT-CORE-98): calls that miss different arguments, or
    pass different numbers of them by position, are different breaks, each with its own lines."""
    out: dict[tuple, _Flagged] = {}
    for a in asked:
        before = a.before()
        for kind, kwarg in _flags(a.at_to, a.call is not None):
            told: object = None
            if kind == "missing_args":
                told = tuple(a.at_to.missing_args)
            elif kind == "too_many_positional" and a.call is not None:
                told = a.call.positional
            failed_before = (kind, kwarg) in before
            key = (kind, kwarg, told, failed_before)
            out.setdefault(key, _Flagged(kind, kwarg, a.at_to, failed_before)).sites += a.sites
    return list(out.values())


# How the code around a use deals with its failure, as the report says it (DT-CORE-99).
_DEALT_WITH = {
    "caught": "The code around it catches that and goes on without it.",
    "replaced": "The code around it catches that and uses something else.",
    "fallback": "It runs only when the `try` before it fails, which DepTime doesn't see happen at this version.",
    "condition": "It runs only after a check of the version, or of what the package has.",
    "types": "Only type checkers read it; it never runs.",
}


class _Handled:
    """Whether the code around a use deals with its failure itself (DT-CORE-99), from what each version says."""

    def __init__(self, asked: Iterable[_Asked]) -> None:
        self.by_site = {id(site): a for a in asked for _, site in a.sites}
        self.missing = {a.at_to.path for a in self.by_site.values() if a.at_to.status == "missing"}
        self.stops: dict[tuple[int, frozenset[str], bool], int | None] = {}

    def why(self, site: snippet.Site) -> str | None:
        """What deals with this use's failure at the new version (a key of `_DEALT_WITH`), or None when nothing does."""
        return self._by(site, site.guards, site.bound)

    def _by(
        self, site: snippet.Site, guards: tuple[snippet.Guard, ...], bound: tuple[snippet.Guard, ...] = ()
    ) -> str | None:
        for g in (*guards, *bound):
            if g.kind in ("types", "condition"):
                return g.kind
            assert g.attempt is not None
            stop = self._stops_at(g)
            if g.kind == "flag":  # it is set by whether the body fails, at either version
                if stop is not None or self._stops_at(g, before=True) is not None:
                    return "condition"
            elif g.kind == "fallback":
                if stop is None:
                    return "fallback"
            elif stop is not None and g in guards:
                if site in g.attempt.sites[stop:]:  # what the handler catches, or a line after it
                    return "replaced" if g.attempt.replaced else "caught"
            elif stop is not None and (g.attempt.replaced or site.in_function):
                # The name is what the handler made of it; when it made nothing, only a function that isn't called
                # is safe.
                return "replaced" if g.attempt.replaced else "caught"
        return None

    def _stops_at(self, guard: snippet.Guard, before: bool = False) -> int | None:
        """The first use in the body of `guard`'s `try` that raises what its handler catches at the new version (or
        the old one, `before`), where the handler takes over. None when none does."""
        assert guard.attempt is not None
        key = (id(guard.attempt), guard.catches, before)
        if key not in self.stops:
            self.stops[key] = None  # while it is being worked out
            sites = guard.attempt.sites
            self.stops[key] = next((i for i, s in enumerate(sites) if self._raises(s, guard, before)), None)
        return self.stops[key]

    def _raises(self, site: snippet.Site, guard: snippet.Guard, before: bool) -> bool:
        """Whether a use in the body raises what `guard` catches, and nothing further in deals with it first."""
        asked = self.by_site.get(id(site))
        check = (asked.at_from if before else asked.at_to) if asked else None
        if asked is None or check is None:
            return False
        kinds = [kind for kind, _ in _flags(check, asked.call is not None)]
        if not any(self._caught_by(site, kind, check) & guard.catches for kind in kinds):
            return False
        depth = next(
            i for i, g in enumerate(site.guards) if g.kind == "caught" and g.attempt is guard.attempt
        )
        return self._by(site, site.guards[depth + 1 :]) is None

    def _caught_by(self, site: snippet.Site, kind: str, check: SymbolCheck) -> set[str]:
        """The exceptions a handler can name to catch this failure."""
        if kind == "missing":
            if site.how == "attribute":
                return {"AttributeError", snippet.ANY}
            if site.how == "name":
                return set()  # its import failed, not this line
            gone = site.how == "module" or check.path.rpartition(".")[0] in self.missing
            return {"ImportError", snippet.ANY} | ({"ModuleNotFoundError"} if gone else set())
        if kind == "raises":
            return {(check.raises or "").partition(":")[0], snippet.ANY}
        return {"TypeError", snippet.ANY}


def _ask(
    dt, spec, change: DependencyChange, read: _Read
) -> tuple[CheckSymbolsResult, dict[str, list[_Asked]]]:
    """check_symbols' answer at each version for every way the project uses each path."""
    name, to, before = spec.name, change.to_version, change.from_version
    paths = dt._code_paths(name, to, read.uses)
    grouped: dict[str, dict[snippet.Call | None, list[tuple[str, snippet.Site]]]] = {
        p: {} for p in paths.values()
    }
    for rel, site in read.sites:
        if site.key in paths:
            grouped[paths[site.key]].setdefault(site.call, []).append((rel, site))
    shapes = [(path, call, sites) for path, by_call in grouped.items() for call, sites in by_call.items()]
    queries = [
        SymbolQuery(path=path, kwargs=list(call.kwargs), positional=call.positional)
        if call is not None
        else SymbolQuery(path=path)
        for path, call, _ in shapes
    ]
    at_to = dt._check_symbols(name, spec, to, queries)
    known = before is not None and dt.store.resolve_version(name, before)[0] is not None
    at_from = dt._check_symbols(name, spec, before, queries).results if known else [None] * len(queries)
    out: dict[str, list[_Asked]] = {path: [] for path in grouped}
    for (path, call, sites), new, old in zip(shapes, at_to.results, at_from, strict=True):
        out[path].append(_Asked(call, sites, new, old))
    return at_to, out


def _check_package(
    dt, spec, change: DependencyChange, read: _Read, alias: str | None = None
) -> tuple[PackageUpgrade, int]:
    name, to, before = spec.name, change.to_version, change.from_version
    at_to, paths = _ask(dt, spec, change, read)
    newest = dt.store.releases(name)[-1]["version"]
    newer = to is not None and (v := _version(to)) is not None and v > Version(newest)
    notes = [alias, at_to.note]
    if newer:
        # DT-CORE-79: the breaks up to the newest indexed release are real; the rest of the way isn't checked yet.
        notes.append(_partial(name, to, newest))
    upgrade = PackageUpgrade(
        change=change,
        resolved_version=at_to.resolved_version,
        exact=at_to.exact,
        uses=len(paths),
        files=len(read.files),
        note=" ".join(n for n in notes if n) or None,
        newer_than_index=newer,
    )
    if at_to.resolved_version is None or not paths:
        return upgrade, 0
    for module, where in read.stars.items():
        detail = f"`from {module} import *`: the names it brings aren't read, so a break in one isn't seen"
        upgrade.notices.append(UpgradeNotice(path=module, status="unknown", detail=detail, locations=where))
    if before and dt.store.resolve_version(name, before)[0] is None:
        extra = f"{before} is older than the earliest indexed release, so uses that fail there too aren't set apart."
        upgrade.note = " ".join(n for n in (upgrade.note, extra) if n)
    row, exact = dt.store.resolve_version(name, to)
    hidden = 0
    handled = _Handled(a for asked in paths.values() for a in asked)

    def suppressed(symbol: str, issue: str) -> bool:
        return any(s.matches(pkg, symbol, issue) for s in dt.suppressions for pkg in {name, change.package})

    for asked in paths.values():
        r = asked[0].at_to  # its status is the path's, whatever a call passes
        if r.status in ("unknown", "not_indexed"):
            where = _locations(x for a in asked for x in a.sites)
            upgrade.notices.append(
                UpgradeNotice(path=r.path, status="unknown", detail=r.hint or r.status, locations=where)
            )
            continue
        for f in _flagged(asked):
            explanation = _explain(f.kind, f.kwarg, f.check, at_to.resolved_version)
            if f.failed_before:
                upgrade.notices.append(
                    UpgradeNotice(
                        path=r.path,
                        status="failing_before",
                        detail=f"Flagged at {before} too: {explanation}",
                        locations=_locations(f.sites),
                    )
                )
                continue
            finding = _finding(dt, spec, f.kind, f.kwarg, f.check, row, exact, to)
            if suppressed(finding.symbol if finding else r.path, finding.issue if finding else f.kind):
                hidden += 1
                continue
            broken: list[tuple[str, snippet.Site]] = []
            guarded: dict[str, list[tuple[str, snippet.Site]]] = {}
            for rel, site in f.sites:
                why = handled.why(site)
                (broken if why is None else guarded.setdefault(why, [])).append((rel, site))
            for why, sites in guarded.items():
                upgrade.notices.append(
                    UpgradeNotice(
                        path=r.path,
                        status="caught" if why == "caught" else "guarded",
                        kwarg=f.kwarg,
                        detail=f"{explanation} {_DEALT_WITH[why]}",
                        locations=_locations(sites),
                    )
                )
            if not broken:
                continue
            upgrade.breaks.append(
                UpgradeBreak(
                    path=r.path,
                    kind=f.kind,
                    kwarg=f.kwarg,
                    missing_args=f.check.missing_args if f.kind == "missing_args" else [],
                    explanation=explanation,
                    locations=_locations(broken),
                    finding=finding,
                    internal=r.internal,
                )
            )
        for kwarg in dict.fromkeys(k for a in asked for k in a.at_to.unchecked_kwargs):
            # DT-CORE-94 (DT-QA-30's R3): a keyword only `**kwargs` takes is one DepTime can't rule out, use by use.
            detail = (
                f"the signature at {at_to.resolved_version} doesn't name {kwarg} and takes it through"
                " **kwargs, so whether it still works is decided when the code runs"
            )
            if (gone := dt._warning_gone(name, r.path, kwarg, row["ordinal"])) is not None:
                last, message = gone
                detail += f". {kwarg} is no longer warned about: the last indexed release that deprecated it is {last}"
                if message:
                    # A notice's detail is capped as a whole, so the quote takes the room left and stays closed.
                    quote = untrusted_text(message, max(MAX_CHARS - len(detail) - len(' ("")'), 1))
                    detail += f' ("{quote}")'
            passing = (x for a in asked if kwarg in a.at_to.unchecked_kwargs for x in a.sites)
            same_before = gone is None and all(
                a.at_from is not None and kwarg in a.at_from.unchecked_kwargs
                for a in asked
                if kwarg in a.at_to.unchecked_kwargs
            )
            upgrade.notices.append(
                UpgradeNotice(
                    path=r.path,
                    status="unknown",
                    kwarg=kwarg,
                    detail=detail,
                    locations=_locations(passing),
                    same_before=same_before,
                )
            )
        deprecated: dict[tuple[str, bool], list[tuple[str, snippet.Site]]] = {}
        for a in asked:
            if a.at_to.deprecated and not _flags(a.at_to, a.call is not None):
                new = not (a.at_from is not None and a.at_from.deprecated)
                deprecated.setdefault((a.at_to.deprecated, new), []).extend(a.sites)
        for (message, new), sites in deprecated.items():
            if suppressed(r.path, "deprecated"):
                hidden += 1
                continue
            since, _ = dt._deprecation(name, r.path)
            upgrade.notices.append(
                UpgradeNotice(
                    path=r.path,
                    status="deprecated",
                    detail=message,
                    new=new,
                    deprecated_in=since,
                    locations=_locations(sites),
                )
            )
    return upgrade, hidden


def _finding(
    dt, spec, kind: str, kwarg: str | None, r: SymbolCheck, row, exact: bool, to: str
) -> Finding | None:
    """The change as explain_error describes it, with the release, the replacements and a proven fix."""
    name = spec.name
    if kind == "missing":
        f = dt._symbol_finding(spec, r.path, row, exact, to)
    elif kind in ("rejected_kwarg", "missing_args"):
        param = kwarg if kind == "rejected_kwarg" else r.missing_args[0]
        signal = "unexpected_kwarg" if kind == "rejected_kwarg" else "missing_argument"
        f = dt._param_finding(spec, dt._constructor(name, r.path), param, signal, row, exact, to)
    else:
        return None
    return dt._act_on(f, {name: to}) if f is not None else None


# ------------------------------------------------------------------------------------------------------ the report
MAX_LOCATIONS_SHOWN = 5


def _md(text: str | None) -> str:
    """Text for a Markdown report: library text is untrusted, so nothing in it renders as markup."""
    if not text:
        return ""
    out = []
    for c in text:
        out.append("\\" + c if c in "\\`*_[]<>|#!~" else c)
    return "".join(out)


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def _use(x: UpgradeNotice) -> str:
    """A notice's use as code: the call with its keyword when the notice is about one keyword (DT-CORE-94)."""
    return f"{x.path}({x.kwarg}=)" if x.kwarg else x.path


def _where(locs: list[UseLocation]) -> str:
    shown = ", ".join(_code(f"{loc.file}:{loc.line}") for loc in locs[:MAX_LOCATIONS_SHOWN])
    more = len(locs) - MAX_LOCATIONS_SHOWN
    return shown + (f" and {more} more" if more > 0 else "")


MAX_QUOTE = 200
_SOURCE_URL = re.compile(r"\s*\(https://\S+\)$")  # a curated hint's page: the JSON has it


def _said(text: str | None) -> str:
    """What the library or its guide says about a replacement, quoted on one line, or ""."""
    said = _SOURCE_URL.sub("", " ".join((text or "").replace("`", "").split()))
    if len(said) > MAX_QUOTE:
        said = said[:MAX_QUOTE].rsplit(" ", 1)[0] + " …"
    said = said.removesuffix(".")  # the sentence around it ends with one
    return f': "{_md(said)}"' if said else ""


def _break_line(b: UpgradeBreak, at: str, quote: bool = True) -> str:
    """One break. A `fix` is a swap ("Fix: a → b") only when it is the same object or argument; otherwise it is what
    the library names instead, with its own words, which can say what else changes (DT-CORE-97)."""
    use = _code(f"{b.path}({b.kwarg}=)" if b.kind == "rejected_kwarg" else b.path)
    reason = {
        "missing": f"missing at {at}",
        "rejected_kwarg": f"the keyword isn't accepted at {at}",
        "missing_args": f"requires {', '.join(_code(a) for a in b.missing_args)} at {at}, which these calls don't pass",
    }.get(b.kind) or _md(b.explanation.replace("`", ""))
    parts = [f"- {use}: {reason.rstrip('.')}."]
    f = b.finding
    if f is not None:
        if b.kind == "missing_args" and f.last_version_with:
            parts.append(
                f"Not required up to {f.last_version_with}, required from {f.first_version_without}."
            )
        elif f.first_version_without and f.last_version_with:
            parts.append(f"Last in {f.last_version_with}, gone in {f.first_version_without}.")
        elif f.first_version_with and f.last_version_without:
            parts.append(f"Added in {f.first_version_with}.")
        if f.fix is not None and f.fix.same_object:
            parts.append(f"Fix: {_code(f.fix.old)} → {_code(f.fix.new)} ({f.fix.source}).")
        elif f.fix is not None:
            said = _said(f.fix.evidence) if quote else ""
            parts.append(f"Use {_code(f.fix.new)} instead ({f.fix.source}){said}.")
        elif f.replacements:
            r = f.replacements[0]
            parts.append(
                f"{_code(r.target)} replaced it, but is gone too."
                if gone_too(r.evidence)
                else f"Try {_code(r.target)} ({r.source}, confidence {r.confidence:.2f})."
            )
            if inverts(r.evidence):
                parts.append("It means the opposite, so change the value too.")
    elif b.kind == "missing" and "; try " in b.explanation:
        parts.append(f"Try {_code(b.explanation.split('; try ', 1)[1].rstrip(').'))}.")
    if b.locations:
        parts.append(f"At {_where(b.locations)}.")
    return " ".join(parts)


def _fold(breaks: list[UpgradeBreak]) -> list[tuple[UpgradeBreak, list[UpgradeBreak]]]:
    """Each break with the missing names under it that a missing module or class takes with it (DT-CORE-69): one
    change to fix, listed once, with every line it reaches."""
    gone = sorted((b.path for b in breaks if b.kind == "missing"), key=len)
    top: dict[str, str] = {}
    for path in gone:
        top[path] = next((g for g in gone if path.startswith(g + ".")), path)
    under: dict[str, list[UpgradeBreak]] = {}
    for b in breaks:
        if b.kind == "missing" and top[b.path] != b.path:
            under.setdefault(top[b.path], []).append(b)
    return [
        (b, under.get(b.path, []) if b.kind == "missing" else [])
        for b in breaks
        if b.kind != "missing" or top[b.path] == b.path
    ]


def _member_fix(b: UpgradeBreak) -> tuple[str, str] | None:
    """What replaces a name a missing module or class takes with it, when its own finding says (DT-CORE-76): the
    fold lists it under its parent, which may have no replacement (mcp 2's `mcp.server.fastmcp` module is gone,
    while its `FastMCP` class has a proven new home)."""
    f = b.finding
    if f is None:
        return None
    if f.fix is not None:
        return f.fix.new, "proven" if f.fix.same_object else "replaced"
    if f.replacements and not gone_too(f.replacements[0].evidence):
        return f.replacements[0].target, "try"
    return None


# How sure the hand-off is of a replacement. Only the same object or argument is "proven": anything else is what the
# library names instead, which can take other arguments, return something else or mean the opposite (DT-CORE-97).
_VERBS = {"proven": "the index proves", "replaced": "the library names", "try": "try"}


_PLAIN = re.compile(r"[^\w.,=() /-]")
MAX_HANDOFF_LINES = 60


def _plain(text: str) -> str:
    """A path, keyword or version as plain characters: the hand-off block carries no text from library source."""
    return _PLAIN.sub("", text)[:200]


def _handoff(result: UpgradeCheckResult) -> list[str]:
    """The block an agent can act on (DT-GTM-07): each confirmed break with every line it reaches and its fix or
    best replacement, as plain names. The model writes the fix; DepTime has decided what is broken."""
    items: list[str] = []
    for p in result.checked:
        at = p.resolved_version or p.change.to_version or ""
        for b, under in _fold(p.breaks):
            locs = [*b.locations, *(loc for u in under for loc in u.locations)]
            use = f"{b.path}({b.kwarg}=)" if b.kind == "rejected_kwarg" else b.path
            what = {
                "missing": "gone",
                "rejected_kwarg": "keyword not accepted",
                "missing_args": "now requires " + ", ".join(b.missing_args),
                "too_many_positional": "takes fewer arguments by position",
                "raises": "only raises",
            }[b.kind]
            step = f"{_plain(use)}: {_plain(what)} in {p.change.package} {_plain(at)}"
            f = b.finding
            if f is not None and f.fix is not None:
                verb = _VERBS["proven" if f.fix.same_object else "replaced"]
                step += f"; {verb} {_plain(f.fix.old)} -> {_plain(f.fix.new)}"
            elif f is not None and f.replacements and not gone_too(f.replacements[0].evidence):
                step += f"; try {_plain(f.replacements[0].target)}"
                if inverts(f.replacements[0].evidence):
                    step += " (it means the opposite, so change the value too)"
            for u in under:
                if (member := _member_fix(u)) is not None:
                    new, how = member
                    step += f"; {_VERBS[how]} {_plain(u.path)} -> {_plain(new)}"
            seen = dict.fromkeys(f"{_plain(loc.file)}:{loc.line}" for loc in locs)  # a line once, in order
            where = ", ".join(seen) or "(no line recorded)"
            items.append(f"- {where}: {step}")

    # DT-GTM-08: an `unknown` is a use DepTime can't rule out, not one it cleared (DT-QA-05 lost 4 sessions on it)
    def listed(status: str) -> list[str]:
        return [
            f"- {', '.join(f'{_plain(loc.file)}:{loc.line}' for loc in x.locations) or '(no line recorded)'}: "
            f"{_plain(_use(x))} in {p.change.package} {_plain(p.resolved_version or p.change.to_version or '')}"
            for p in result.checked
            for x in p.notices
            if x.status == status and not x.same_before
        ]

    unsure, caught = listed("unknown"), listed("caught")
    if not items and not unsure and not caught:
        return []
    more = "- and {} more: run `deptime check-upgrade --format json` for all"
    shown = items[:MAX_HANDOFF_LINES]
    if len(items) > len(shown):
        shown.append(more.format(len(items) - len(shown)))
    tail: list[str] = []
    for title, found in (
        (
            "These uses fail at the new version too, but the code catches that and goes on without them, so the check"
            " doesn't count them: fix each one whose feature the project still needs.",
            caught,
        ),
        (
            "DepTime can't tell whether these uses still work at the new version: check each one yourself.",
            unsure,
        ),
    ):
        room = max(MAX_HANDOFF_LINES - len(shown) - len(tail), 10)
        if found:
            tail += [title, *found[:room]]
        if len(found) > room:
            tail.append(more.format(len(found) - room))
    return [
        "<details><summary>For a coding agent</summary>",
        "",
        "```text",
        # DT-GTM-09 (from DT-QA-26): the block also shows when DepTime confirmed no break but can't tell about
        # some uses, and says what to do without a replacement (the agent left 3 breaks it found as "not clear")
        *(
            [
                "DepTime confirmed these uses break with this update (failing at the new version, not at the old).",
                "Fix these lines. Where no replacement is given, find how the new version does the same thing (its"
                " source, release notes or migration guide) and rewrite the code to it.",
                *(
                    [
                        'Where it says "the library names", check how the new name is called and what it returns'
                        " before you use it: it isn't always a straight swap."
                    ]
                    if any(_VERBS["replaced"] in line for line in shown)
                    else []
                ),
                *shown,
            ]
            if shown
            else ["DepTime confirmed no break in this update."]
        ),
        *tail,
        "Deprecations still work, and uses that fail at the old version too aren't caused by this update.",
        *(["Then run deptime check-upgrade again: it should find no breaks."] if shown else []),
        "```",
        "",
        "</details>",
        "",
    ]


def _caught(result: UpgradeCheckResult) -> list[UpgradeNotice]:
    return [x for p in result.checked for x in p.notices if x.status == "caught"]


def _update(c: DependencyChange) -> str:
    return _md(f"{c.package} {c.from_version} → {c.to_version}")


def _headline(result: UpgradeCheckResult) -> list[str]:
    """The verdict, then each update that wasn't checked and why (DT-CORE-79, DT-CORE-80): "No breaks found" only
    ever names updates that were checked."""
    n = result.breaks
    answered = [p for p in result.checked if p.resolved_version is not None]
    checked = ", ".join(
        _update(p.change) + (f" (checked up to {_md(p.resolved_version)})" if p.newer_than_index else "")
        for p in answered
    )
    lines = []
    if n:
        lines += [f"**{n} break{'' if n == 1 else 's'} found** in this project's code: {checked}.", ""]
    elif answered:
        lines += [f"**No breaks found** in this project's code: {checked}.", ""]
    if caught := len({(loc.file, loc.line) for x in _caught(result) for loc in x.locations}):
        lines += [
            f"{caught} use{' stops' if caught == 1 else 's stop'} working at the new version where the code catches the"
            " failure and goes on without it, so look at what you lose (listed below).",
            "",
        ]
    for p in result.checked:  # the project's own module has the package's name (DT-CORE-109)
        if p.resolved_version is None:
            lines += [f"**Not checked:** {_update(p.change)}. {_md(p.note)}", ""]
    for c in result.not_indexed:
        lines += [f"**Not checked:** {_update(c)}. {_md(c.note)}", ""]
    if result.pins_unread:
        files = "; ".join(
            f"{_code(where)} ({_md(why)})"
            for where, _, why in (x.partition(": ") for x in result.pins_unread)
        )
        lines += [
            f"**Not read:** {files}. The updates in {'it' if len(result.pins_unread) == 1 else 'them'}"
            " weren't checked.",
            "",
        ]
    if result.unresolved:
        found = "; ".join(
            f"{_code(where)} ({_code(what)})"
            for where, _, what in (x.partition(": ") for x in result.unresolved[:MAX_UNREADABLE_LISTED])
        )
        more = len(result.unresolved) - MAX_UNREADABLE_LISTED
        lines += [
            f"**Not checked:** DepTime reads no version from {found}{f' and {more} more' if more > 0 else ''}. To check"
            " one, pass its versions: `deptime check-upgrade --package NAME --from OLD --to NEW`.",
            "",
        ]
    if not lines and any(c.note for c in result.skipped):
        lines += ["**Nothing was checked.**", ""]  # a version that isn't one: the line below says which
    elif not lines:
        lines += ["No pinned version of a package DepTime covers changed, so nothing was checked.", ""]
    return lines


# How a report begins, in each format: `--output` replaces only a file that starts like one (`cli._can_write`).
REPORT_TITLE = "## DepTime upgrade check"
REPORT_JSON = '{\n  "project": '


def to_markdown(result: UpgradeCheckResult) -> str:
    lines = [REPORT_TITLE, "", *_headline(result)]
    for p in result.checked:
        if p.resolved_version is None:
            continue  # named at the top, with why
        c = p.change
        head = f"### {c.package} {c.from_version} → {c.to_version}"
        lines += [head, ""]
        facts = [
            f"{p.uses} name{'' if p.uses == 1 else 's'} used in {p.files} file{'' if p.files == 1 else 's'}"
        ]
        if c.source:
            facts.append(f"read from {_code(c.source)}")
        if p.newer_than_index:
            facts.append(f"checked up to {p.resolved_version}, the newest indexed release")
        elif p.resolved_version and not p.exact:
            facts.append(f"answered for {p.resolved_version}, the nearest indexed release")
        lines += ["; ".join(facts) + ".", ""]
        if p.breaks:
            at = p.resolved_version or c.to_version or ""
            lines.append("**Breaks**")
            for b, under in _fold(p.breaks):
                lines.append(_break_line(b, at))
                if under:
                    shown = "; ".join(
                        _code(u.path)
                        + (
                            f" (use {_code(m[0])})"
                            if (m := _member_fix(u)) and m[1] != "try"
                            else f" (try {_code(m[0])})"
                            if m
                            else ""
                        )
                        + (f" at {_where(u.locations)}" if u.locations else "")
                        for u in under
                    )
                    lines.append(f"  - Missing with it: {shown}.")
            lines.append("")
        groups = [
            (
                "caught",
                "Stops working, but the code catches the failure and goes on without it, so the check passes",
                lambda x: True,
                True,
            ),
            ("deprecated", "Deprecated at the new version", lambda x: x.new, True),
            ("deprecated", "Already deprecated at the old version", lambda x: not x.new, False),
            (
                "failing_before",
                "Flagged at the old version too, so not caused by this update",
                lambda x: True,
                False,
            ),
            (
                "guarded",
                "In code that handles both versions itself, so not breaks",
                lambda x: True,
                False,
            ),
            (
                "unknown",
                "DepTime can't tell, so check these yourself (never fails the check)",
                lambda x: not x.same_before,
                False,
            ),
        ]
        same = [x for x in p.notices if x.same_before]
        for status, title, keep, shown in groups:
            items = [x for x in p.notices if x.status == status and keep(x)]
            if not items:
                continue
            lines.append(f"**{title}**" if shown else f"<details><summary>{title}: {len(items)}</summary>\n")
            for x in items:
                since = f" (since {x.deprecated_in})" if x.deprecated_in else ""
                at = f" At {_where(x.locations)}." if x.locations else ""
                detail = _md(x.detail).rstrip()
                stop = "" if not detail or detail[-1] in ".!?" else "."
                lines.append(f"- {_code(_use(x))}{since}: {detail}{stop}{at}")
            lines += [""] if shown else ["", "</details>", ""]
        if same:
            uses = [_code(_use(x)) for x in same]
            more = f" and {len(uses) - MAX_LOCATIONS_SHOWN} more" if len(uses) > MAX_LOCATIONS_SHOWN else ""
            lines += [
                f"{len(same)} keyword{' goes' if len(same) == 1 else 's go'} through `**kwargs` at both versions the"
                f" same way, so nothing shows a change: {', '.join(uses[:MAX_LOCATIONS_SHOWN])}{more}.",
                "",
            ]
        if p.note:
            lines += [_md(p.note), ""]
    if result.not_covered:
        names = ", ".join(f"{c.package} {c.from_version} → {c.to_version}" for c in result.not_covered)
        lines += [f"Not covered by DepTime's index, so not checked: {_md(names)}.", ""]
    if result.skipped:
        names = ", ".join(
            f"{_md(c.package)} {_md(c.to_version)} (added)"
            if c.from_version is None
            else f"{_md(c.package)} {_md(c.from_version)} (removed)"
            if c.to_version is None
            else f"{_update(c)} ({_md(c.note)})"
            for c in result.skipped
        )
        lines += [f"No update to check: {names}.", ""]
    if result.note:
        lines += [_md(result.note), ""]
    lines += _handoff(result)
    lines.append(
        "DepTime reads the code and the index; it runs nothing and asks no model. A break is a use the index shows"
        " failing at the new version and not at the old one."
    )
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------- GitHub annotations
def _escape(text: str, prop: bool = False) -> str:
    """A workflow command's data (or property value, `prop`): a newline in library text can't start a command."""
    out = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return out.replace(":", "%3A").replace(",", "%2C") if prop else out


def _annotation(level: str, loc: UseLocation | None, prefix: str, title: str, message: str) -> str:
    """A workflow command; with no `loc`, it is about the whole update, not a line."""
    if loc is None:
        return f"::{level} title={_escape(title, True)}::{_escape(message)}"
    file = f"{prefix}/{loc.file}" if prefix else loc.file
    return f"::{level} file={_escape(file, True)},line={loc.line},title={_escape(title, True)}::{_escape(message)}"


def to_annotations(result: UpgradeCheckResult, prefix: str = "") -> str:
    """GitHub Actions workflow commands (DT-GTM-06): an error on each line a break reaches, a warning on each line a
    newly deprecated name is used or a caught failure is. `prefix` is the project's directory relative to the repository's root."""
    lines = [
        _annotation(
            "warning",
            None,
            prefix,
            f"DepTime: {c.package} {c.from_version} → {c.to_version} wasn't checked",
            c.note or "",
        )
        for c in result.not_indexed
    ]
    lines += [
        _annotation(
            "warning",
            None,
            prefix,
            f"DepTime: {where} changed and wasn't checked",
            f"DepTime reads no version from it ({what}).",
        )
        for where, _, what in (x.partition(": ") for x in result.unresolved[:MAX_UNREADABLE_LISTED])
    ]
    for p in result.checked:
        c = p.change
        at = p.resolved_version or c.to_version or ""
        if p.newer_than_index:  # DT-CORE-79
            title = f"DepTime: {c.package} {c.from_version} → {c.to_version} was checked up to {p.resolved_version}"
            message = f"{c.to_version} isn't in DepTime's index yet. " + _partial(
                c.package, c.to_version or "", p.resolved_version or ""
            )
            lines.append(_annotation("warning", None, prefix, title, message))
        for b in p.breaks:
            title = f"DepTime: {c.package} {c.from_version} → {c.to_version} breaks {b.path}"
            message = _break_line(b, at, quote=False).removeprefix("- ").split(" At `", 1)[0].replace("`", "")
            lines += [_annotation("error", loc, prefix, title, message) for loc in b.locations]
        for x in p.notices:
            if x.status == "caught" or (x.status == "deprecated" and x.new):
                title = (
                    f"DepTime: {_use(x)} stops working in {c.package} {c.to_version}"
                    if x.status == "caught"
                    else f"DepTime: {x.path} is deprecated in {c.package} {c.to_version}"
                )
                lines += [
                    _annotation("warning", loc, prefix, title, untrusted_text(x.detail) or "")
                    for loc in x.locations
                ]
    return "\n".join(lines) + ("\n" if lines else "")
