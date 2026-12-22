"""The packages and versions a project pins, and what changed between two revisions of its files (DT-CORE-66).

Read as text, never installed or imported (Invariant 1). A project's pins come from, in this order:

- `uv.lock` or `poetry.lock`, at any depth (DT-CORE-74: one project per folder of a monorepo): the resolved version
  of every package (`[[package]]` tables) but the lockfile's own project;
- requirements files, at any depth (DT-CORE-71: Dependabot updates `backend/requirements.txt` with no directory in its
  title): a `.txt` or `.in` file with `requirements` in its name or under a `requirements/` directory, and
  `constraints*.txt`, following `-r` includes inside the project: lines that pin one version with `==` (or `===`).
  Virtual environments, build output and hidden directories are left out;
- `pyproject.toml`, at any depth: `[project]` dependencies, optional dependencies and `[dependency-groups]` pinned with
  `==`, and Poetry's dependencies written as an exact version (`"1.2.3"`, `"==1.2.3"`, `{version = "1.2.3"}`).

A file is read at a git revision from git's own store, so a pull request's base and head can be compared without
checking either out. A range (`>=1.2`) is not a pin: the version it resolves to is unknown. A range that changes, and a
change in a file DepTime has no reader for (`Pipfile.lock`), are named rather than passed over (`unresolved`,
DT-CORE-101). In a repository of several projects, `elsewhere` says whose code an update isn't about (DT-CORE-100).
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

LOCKFILES = ("uv.lock", "poetry.lock")
MAX_INCLUDES = 20  # `-r` files followed from one requirements file
_SKIP_DIRS = {
    "node_modules",
    "site-packages",
    "__pycache__",
    "venv",
    "env",
    "build",
    "dist",
}  # and any `.name`
_POETRY_EXACT = re.compile(r"^\s*(?:==\s*)?v?(\d[\w.!+-]*)\s*$")
_POETRY_RANGE = re.compile(r"[\w.,<>=!~^*| +-]{1,80}")
# Files that say which versions a project uses and that DepTime has no reader for: a lockfile, and a list of ranges.
_UNREAD_LOCK = re.compile(r"Pipfile\.lock|pdm\.lock|pixi\.lock|pylock(?:\.[\w-]+)?\.toml|conda-lock\.ya?ml")
_UNREAD_LIST = re.compile(r"Pipfile|setup\.py|setup\.cfg|pixi\.toml|environment[\w.-]*\.ya?ml")


@dataclass(frozen=True)
class Pin:
    package: str  # canonical distribution name
    version: str
    source: str  # the file it was read from, relative to the project


@dataclass(frozen=True)
class Change:
    package: str
    from_version: str | None  # None: added at head
    to_version: str | None  # None: removed at head
    source: str
    files: tuple[str, ...] = field(
        default=(), compare=False
    )  # every file that makes this change, `source` first


@dataclass
class Pins:
    """Every pin a project's files give, by file (a package may be pinned in several)."""

    by_file: dict[str, dict[str, str]] = field(default_factory=dict)
    several: dict[str, dict[str, tuple[str, ...]]] = field(default_factory=dict)
    """The packages a lockfile holds at more than one version (one per range of Pythons), oldest first; `by_file` has
    the newest."""
    ranges: dict[str, dict[str, str]] = field(
        default_factory=dict
    )  # packages named without one version: `>=1.2`
    problems: list[str] = field(default_factory=list)  # files that couldn't be read, with the reason
    tree: Tree | None = field(default=None, repr=False, compare=False)

    def versions(self, package: str) -> dict[str, str]:
        """file -> the version it pins `package` at."""
        name = canonicalize_name(package)
        return {f: pins[name] for f, pins in self.by_file.items() if name in pins}

    def all(self) -> list[Pin]:
        return [Pin(p, v, f) for f, pins in self.by_file.items() for p, v in sorted(pins.items())]

    def _held(self, rel: str, package: str) -> tuple[str, ...]:
        """Every version `rel` pins `package` at."""
        one = self.by_file.get(rel, {}).get(package)
        return self.several.get(rel, {}).get(package) or ((one,) if one is not None else ())


def _nfc(path: str) -> str:
    """macOS may list an accented letter as two characters where git stores one: the same file, compared as one."""
    return unicodedata.normalize("NFC", path)


def _decode(raw: bytes) -> str:
    """A file's text, without the byte-order mark some Windows editors write (DT-CORE-81): it would make a requirements
    file's first line an invalid requirement. Windows PowerShell's `>` writes UTF-16."""
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return raw.decode(encoding, errors="replace").replace("\r\n", "\n").replace("\r", "\n")


class Tree:
    """A project's files: the working tree, or a git revision of it."""

    def __init__(self, root: Path, rev: str | None = None) -> None:
        self.root = root
        self.rev = rev
        self._listing: dict[str, str] | None = None  # path -> the path on disk, or the blob in git
        self._texts: dict[str, str] = {}

    def _git(self, *args: str, stdin: bytes | None = None) -> bytes:
        out = subprocess.run(["git", "-C", str(self.root), *args], input=stdin, capture_output=True)
        if out.returncode != 0:
            raise OSError(out.stderr.decode("utf-8", "replace").strip() or f"git {' '.join(args)} failed")
        return out.stdout

    def _list(self) -> dict[str, str]:
        if self._listing is None:
            found: dict[str, str] = {}
            if self.rev is None:
                for top, dirs, names in os.walk(self.root):
                    dirs[:] = [d for d in dirs if not _skipped(d)]
                    rel = Path(top).relative_to(self.root)
                    found.update((_nfc(path), path) for path in ((rel / n).as_posix() for n in names))
            else:
                # `-z`: without it git quotes a path that isn't ASCII (DT-CORE-101). Paths are from the repository's
                # root, and the project may be a directory in it.
                out = self._git("ls-tree", "-r", "-z", "--full-tree", self.rev)
                prefix = _nfc(self._git("rev-parse", "--show-prefix").decode("utf-8", "replace").rstrip("\n"))
                for entry in out.decode("utf-8", "replace").split("\0"):
                    facts, _, path = entry.partition("\t")
                    if " blob " in facts and (path := _nfc(path)).startswith(prefix):
                        found[path.removeprefix(prefix)] = facts.split()[2]
            self._listing = dict(sorted(found.items()))
        return self._listing

    def files(self) -> list[str]:
        """Paths relative to the project root, POSIX style."""
        return list(self._list())

    def load(self, rels: Iterable[str]) -> None:
        """Read these files of a git revision in one go: a large repository has hundreds."""
        blobs = self._list()
        wanted = [r for r in rels if r in blobs and r not in self._texts] if self.rev is not None else []
        if not wanted:
            return
        out = self._git("cat-file", "--batch", stdin="".join(f"{blobs[r]}\n" for r in wanted).encode())
        at = 0
        for rel in wanted:  # `<blob> blob <size>`, the bytes, a newline
            end = out.index(b"\n", at)
            head = out[at:end].split()
            if len(head) != 3:  # `<blob> missing`
                raise OSError(f"{rel}: git has no such object")
            at = end + 1 + int(head[2])
            self._texts[rel] = _decode(out[end + 1 : at])
            at += 1

    def read(self, rel: str) -> str | None:
        """The file's text; None when there is no such file."""
        if self.rev is not None:
            self.load([rel])
        elif rel not in self._texts:
            path = self.root / self._list().get(_nfc(rel), rel)
            if path.is_file():
                self._texts[rel] = _decode(path.read_bytes())
        return self._texts.get(rel)


def _skipped(directory: str) -> bool:
    return directory.startswith(".") or directory in _SKIP_DIRS


def _visible(rel: str) -> bool:
    return not any(_skipped(d) for d in rel.split("/")[:-1])


def _is_requirements(rel: str) -> bool:
    """`requirements*.txt`, `dev-requirements.txt`, `requirements.in`, `constraints.txt`, or a `.txt` or `.in` file
    under a `requirements/` directory, outside skipped directories."""
    *dirs, name = rel.split("/")
    if not name.endswith((".txt", ".in")) or not _visible(rel):
        return False
    return "requirements" in name or name.startswith("constraints") or "requirements" in dirs


def _is_lockfile(rel: str) -> bool:
    return rel.rpartition("/")[2] in LOCKFILES and _visible(rel)


def _is_pyproject(rel: str) -> bool:
    return rel.rpartition("/")[2] == "pyproject.toml" and _visible(rel)


def _own_project(pkg: dict) -> bool:
    """uv's entry for the project the lockfile belongs to: `source = { editable = "." }` (or `virtual`)."""
    source = pkg.get("source")
    return isinstance(source, dict) and "." in (source.get("editable"), source.get("virtual"))


def _shape(value: object, kind: type, where: str):
    """`value` if it is a `kind` (a table or an array); else a ValueError that names the key, so a file shaped
    unexpectedly is reported as not read rather than crashing the check (DT-CORE-80)."""
    if not isinstance(value, kind):
        what = "an array" if kind is list else "a table"
        raise ValueError(f"{where} is a {type(value).__name__}, not {what}")
    return value


def _version(raw: str) -> str | None:
    try:
        return str(Version(raw))
    except InvalidVersion:
        return None


@dataclass
class _Named:
    """The packages one file names: the version it pins each at, or the range it gives."""

    pins: dict[str, str] = field(default_factory=dict)
    ranges: dict[str, str] = field(default_factory=dict)

    def add(self, line: str) -> None:
        """`name==1.2.3` or `name>=1.2` (extras and markers allowed); anything else names no version."""
        try:
            req = Requirement(line)
        except InvalidRequirement:
            return
        if req.url:
            return
        name = canonicalize_name(req.name)
        specs = list(req.specifier)
        if len(specs) == 1 and specs[0].operator in ("==", "===") and "*" not in specs[0].version:
            if (v := _version(specs[0].version)) is not None:
                self.pins.setdefault(name, v)
        else:
            self.ranges.setdefault(name, str(req.specifier))

    def include(self, other: _Named) -> None:
        self.pins = {**other.pins, **self.pins}  # a file's own line wins over the one it includes
        self.ranges = {**other.ranges, **self.ranges}


def _lock_pins(text: str) -> dict[str, tuple[str, ...]]:
    """Each package's versions, oldest first: uv keeps one for each range of Pythons that needs its own."""
    data = tomllib.loads(text)
    out: dict[str, set[str]] = {}
    for pkg in _shape(data.get("package", []), list, "[[package]]"):
        if not isinstance(pkg, dict) or not isinstance(pkg.get("name"), str) or _own_project(pkg):
            continue
        if isinstance(pkg.get("version"), str) and (v := _version(pkg["version"])) is not None:
            out.setdefault(canonicalize_name(pkg["name"]), set()).add(v)
    return {name: tuple(sorted(versions, key=Version)) for name, versions in out.items()}


def _requirements(tree: Tree, rel: str, seen: set[str]) -> _Named:
    out = _Named()
    if rel in seen or len(seen) > MAX_INCLUDES:
        return out
    seen.add(rel)
    text = tree.read(rel)
    if text is None:
        return out
    joined = re.sub(r"\\\n", " ", text)  # line continuations
    for raw in joined.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        if m := re.match(r"^(?:-r|--requirement)(?:\s+|=)(\S+)", line):
            if PurePosixPath(m.group(1)).is_absolute() or Path(m.group(1)).is_absolute():
                continue
            inc = PurePosixPath(rel).parent / m.group(1)
            parts: list[str] = []
            for part in inc.parts:  # stay inside the project
                if part == "..":
                    if not parts:
                        break
                    parts.pop()
                elif part != ".":
                    parts.append(part)
            else:
                out.include(_requirements(tree, "/".join(parts), seen))
            continue
        if line.startswith("-"):
            continue
        out.add(re.split(r"\s+--?\w", line, maxsplit=1)[0])  # `--hash=...` and other per-line options
    return out


def _pyproject(text: str) -> _Named:
    data = tomllib.loads(text)
    lines: list[str] = []
    project = _shape(data.get("project", {}), dict, "[project]")
    lines += _shape(project.get("dependencies", []) or [], list, "project.dependencies")
    optional = _shape(project.get("optional-dependencies", {}) or {}, dict, "project.optional-dependencies")
    for key, group in optional.items():
        lines += _shape(group or [], list, f"project.optional-dependencies.{key}")
    for key, group in _shape(data.get("dependency-groups", {}) or {}, dict, "[dependency-groups]").items():
        lines += _shape(group or [], list, f"dependency-groups.{key}")
    out = _Named()
    for line in lines:
        if isinstance(line, str):
            out.add(line)
    poetry = _shape(_shape(data.get("tool", {}), dict, "[tool]").get("poetry", {}), dict, "[tool.poetry]")
    tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {})]
    groups = _shape(poetry.get("group", {}) or {}, dict, "tool.poetry.group")
    tables += [g.get("dependencies", {}) for g in groups.values() if isinstance(g, dict)]
    for table in tables:
        for name, spec in _shape(table or {}, dict, "a [tool.poetry] dependencies table").items():
            if (name := canonicalize_name(name)) == "python":
                continue
            raw = spec.get("version") if isinstance(spec, dict) else spec
            if not isinstance(raw, str):
                continue
            if (m := _POETRY_EXACT.match(raw)) and (v := _version(m.group(1))):
                out.pins.setdefault(name, v)
            elif _POETRY_RANGE.fullmatch(raw):
                out.ranges.setdefault(name, raw.strip())
    return out


def read_pins(root: Path, rev: str | None = None) -> Pins:
    """Every pin the project's files give, from the working tree or a git revision."""
    tree = Tree(root, rev)
    pins = Pins(tree=tree)
    files = sorted(tree.files(), key=lambda f: (f.count("/"), f))
    locks = [f for f in files if _is_lockfile(f)]
    reqs = [f for f in files if _is_requirements(f)]
    projects = [f for f in files if _is_pyproject(f)]
    tree.load([*locks, *reqs, *projects])
    for lock in locks:
        try:
            held = _lock_pins(tree.read(lock) or "")
        except (OSError, ValueError) as exc:  # a TOML error is a ValueError
            pins.problems.append(f"{lock}: {type(exc).__name__}: {exc}")
            continue
        pins.by_file[lock] = {name: versions[-1] for name, versions in held.items()}
        if several := {name: versions for name, versions in held.items() if len(versions) > 1}:
            pins.several[lock] = several
    for rel in [*reqs, *projects]:
        try:
            named = _requirements(tree, rel, set()) if rel in reqs else _pyproject(tree.read(rel) or "")
        except (OSError, ValueError) as exc:
            # One in a subdirectory that isn't TOML is a template or a test's input, not a project.
            if rel in reqs or rel == "pyproject.toml" or isinstance(exc, OSError):
                pins.problems.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        if named.pins:
            pins.by_file[rel] = named.pins
        if ranges := {name: spec for name, spec in named.ranges.items() if name not in named.pins}:
            pins.ranges[rel] = ranges
    return pins


def project_name(root: Path) -> str | None:
    """The project's own distribution name (`[project]` or `[tool.poetry]` in pyproject.toml): a lockfile lists it,
    and its version changing is no dependency update."""
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    tables = [t for t in (data.get("project"), poetry) if isinstance(t, dict)]
    name = next((t["name"] for t in tables if isinstance(t.get("name"), str) and t["name"]), None)
    return canonicalize_name(name) if name else None


def _home(rel: str) -> str:
    """The directory of the project a file belongs to: its own, or the one that holds its `requirements/`."""
    dirs = rel.split("/")[:-1]
    return "/".join(dirs[: dirs.index("requirements")] if "requirements" in dirs else dirs)


def _up(directory: str) -> Iterator[str]:
    """A directory and each one above it, to the root (`""`)."""
    while directory:
        yield directory
        directory = directory.rpartition("/")[0]
    yield ""


def _moves(old: tuple[str, ...], new: tuple[str, ...]) -> list[tuple[str, str]]:
    """The updates between the versions one file holds of a package before and after (both oldest first)."""
    gone, came = [v for v in old if v not in new], [v for v in new if v not in old]
    if len(gone) == len(came):
        return list(zip(gone, came, strict=True))
    out = []
    for v in gone:  # the Pythons that used it move to the next version up
        targets = came or list(new)
        out.append((v, next((n for n in targets if Version(n) > Version(v)), targets[-1])))
    for v in came:
        if v not in {b for _, b in out}:
            out.append((next((o for o in reversed(old) if Version(o) < Version(v)), old[0]), v))
    return out


def changes(base: Pins, head: Pins, packages: set[str] | None = None) -> list[Change]:
    """Each package whose pinned version a file changes between `base` and `head`, once per (package, from, to).
    A package added or removed at head is listed with None on that side; a pin that moves to another file of the same
    project is an update, and one that becomes a range (or was one) is `unresolved`'s to name."""
    out: dict[tuple[str, str | None, str | None], list[str]] = {}
    rels = sorted(set(base.by_file) | set(head.by_file))

    def moved(rel: str, name: str, here: Pins, there: Pins) -> str | None:
        """Another file of the project that pins `name` in `here` and not in `there`."""
        home = _home(rel)
        return next(
            (
                f
                for f in rels
                if f != rel and _home(f) == home and here._held(f, name) and not there._held(f, name)
            ),
            None,
        )

    for rel in rels:
        for name in sorted(set(base.by_file.get(rel, {})) | set(head.by_file.get(rel, {}))):
            if packages is not None and name not in packages:
                continue
            old, new = base._held(rel, name), head._held(rel, name)
            if old == new:
                continue
            if not new:
                if name in head.ranges.get(rel, {}) or moved(rel, name, head, base):
                    continue
                found: list[tuple[str | None, str | None]] = [(old[-1], None)]
            elif not old:
                before = moved(rel, name, base, head)
                if before is None and name in base.ranges.get(rel, {}):
                    continue
                found = [*_moves(base._held(before, name), new)] if before else [(None, new[-1])]
            else:
                found = [*_moves(old, new)]
            for a, b in found:
                out.setdefault((name, a, b), []).append(rel)
    return [Change(name, a, b, files[0], tuple(files)) for (name, a, b), files in out.items()]


def elsewhere(change: Change, files: Iterable[str], pins: Pins) -> dict[str, str]:
    """The Python files `change` isn't about, each with the pin file that says so (DT-CORE-100). In a repository of
    several projects, a file follows the nearest directory above it that pins the package: it is left out when no file
    there makes this change. With no pin above it, it is left out when a directory above it names a range and isn't
    above the change (a sibling project). Code that nothing speaks for is checked."""
    files = [_nfc(f) for f in files]
    code = {d for f in files for d in _up(f.rpartition("/")[0])}

    def home(rel: str) -> str:
        """`docker/requirements.txt`, with no Python beside it, speaks for the code of the directory above."""
        return next((d for d in _up(_home(rel)) if d in code), "")

    changed = {home(f) for f in change.files}
    pinned: dict[str, str] = {}
    ranged: dict[str, str] = {}
    for named, out in ((pins.by_file, pinned), (pins.ranges, ranged)):
        for rel, names in named.items():
            if change.package in names:
                out.setdefault(home(rel), rel)
    above = {d for c in changed for d in _up(c)}
    left: dict[str, str] = {}
    for file in files:
        dirs = list(_up(file.rpartition("/")[0]))
        nearest = next((d for d in dirs if d in changed or d in pinned), None)
        if nearest is None:
            nearest = next((d for d in dirs if d in ranged and d not in above), None)
            if nearest is not None:
                left[file] = ranged[nearest]
        elif nearest not in changed:
            left[file] = pinned[nearest]
    return left


def _mentions(text: str, name: str, lock: bool) -> set[str]:
    """What a file DepTime doesn't read says about a package: in a lockfile, the start of its entry (the version is
    there, or a hash that changes with it); in a list of ranges, the lines that name it."""
    word = re.escape(name).replace(r"\-", "[-_.]+")
    if not lock:
        named = re.compile(rf"(?<![\w./-]){word}(?![\w/-]|\.\w)", re.IGNORECASE)
        return {line.strip() for line in text.splitlines() if named.search(line)}
    entry = re.compile(
        rf"""(?:\bname["']?\s*[:=]\s*["']?{word}["']?\s*$|"{word}"\s*:\s*\{{|/{word}-(?=\d))""",
        re.IGNORECASE | re.MULTILINE,
    )
    return {re.split(r"[}]|\n\s*\n", text[m.start() : m.end() + 200])[0] for m in entry.finditer(text)}


def unresolved(base: Pins, head: Pins, packages: Iterable[str]) -> list[str]:
    """The changes to `packages` that give no two versions to compare (DT-CORE-101), each as `file: what changed`: a
    range, and a file DepTime has no reader for. One that a pin in the same directory or above speaks for isn't
    listed."""
    packages = sorted(packages)
    out: list[str] = []

    def pinned(rel: str, name: str) -> Iterator[str]:
        over = set(_up(_home(rel)))
        return (f for f in head.by_file if f != rel and name in head.by_file[f] and _home(f) in over)

    def said(pins: Pins, rel: str, name: str) -> str | None:
        if held := pins._held(rel, name):
            return f"=={held[-1]}"
        spec = pins.ranges.get(rel, {}).get(name)
        return "any version" if spec == "" else spec

    for rel in sorted(set(base.ranges) | set(head.ranges)):
        for name in packages:
            if name not in base.ranges.get(rel, {}) and name not in head.ranges.get(rel, {}):
                continue
            a, b = said(base, rel, name), said(head, rel, name)
            if a and b and a != b and not any(pinned(rel, name)):
                out.append(f"{rel}: {name} {a} → {b}")
    if base.tree is None or head.tree is None:
        return out
    before = set(base.tree.files())
    for rel in head.tree.files():
        file = rel.rpartition("/")[2]
        lock = _UNREAD_LOCK.fullmatch(file) is not None
        if rel not in before or not _visible(rel) or not (lock or _UNREAD_LIST.fullmatch(file)):
            continue
        old, new = base.tree.read(rel), head.tree.read(rel)
        if old is None or new is None or old == new:
            continue
        names = []
        for name in packages:
            a, b = _mentions(old, name, lock), _mentions(new, name, lock)
            # A requirements file that didn't change may be older than the lockfile that did.
            spoken_for = any(
                not lock or f.rpartition("/")[2] in LOCKFILES or base._held(f, name) != head._held(f, name)
                for f in pinned(rel, name)
            )
            if a and b and a != b and not spoken_for:
                names.append(name)
        if names:
            out.append(f"{rel}: {', '.join(names)}")
    return out
