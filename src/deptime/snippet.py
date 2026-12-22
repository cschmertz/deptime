"""The names a code snippet uses from one package, for `check_symbols(code=...)` (DT-CORE-07).

Read with `ast`, never run. What counts: the package's modules and names it imports, the attribute chains it reads
off them (`np.linalg.norm`), the keyword arguments of each call to one (`httpx.Client(timeout=5)`), and the attributes
it reads off an object it builds by calling one (`client = httpx.Client()` then `client.get(...)`) or annotates as one
(`def f(client: httpx.Client)`), which only count once the index shows the path is a class (`query.py`). A name stands
for something in its own scope only (DT-CORE-109).

Each use also says what guards it (DT-CORE-99): a `try` that catches its failure by name, the fallback such a `try` runs
instead, or a test of the package's version or of what it has. `upgrade.py` decides what a guard excuses, since that
takes both versions' answers.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal

MAX_CODE_CHARS = 100_000


Key = (
    str | tuple[str, str]
)  # a dotted path, or (path the object was built by calling, attribute read off the object)


@dataclass(frozen=True)
class Call:
    """What one call passes: how many arguments by position (DT-CORE-34), or None when it spreads `*args` or
    `**kwargs`, which may cover any parameter; and its keywords."""

    positional: int | None
    kwargs: tuple[str, ...] = ()


@dataclass(eq=False)
class Attempt:
    """The body of a `try` (or `with suppress(...)`): the uses it holds, in order, and whether its handler puts
    something in their place (another import or definition of the name, another use of the package)."""

    sites: list[Site] = field(default_factory=list)
    replaced: bool = False


@dataclass(frozen=True)
class Guard:
    """What decides whether a use runs, or what happens when it fails:

    - caught: in the body of a `try` that handles `catches` and goes on (nothing, when its handlers raise again);
    - fallback: in the handler of `catches`, so it runs only when the body fails;
    - flag: under a name such a `try` sets on both ways out (`HAS_X = True`, `HAS_X = False`);
    - condition: under a test of the package's version or of what it has;
    - types: under `if TYPE_CHECKING`, which never runs.
    """

    kind: Literal["caught", "fallback", "flag", "condition", "types"]
    attempt: Attempt | None = None
    catches: frozenset[str] = frozenset()


@dataclass(frozen=True, eq=False)
class Site:
    """One use of the package in the code: what, on which line, and what it passes when it is a call (DT-CORE-98:
    each call is judged by itself, so a correct one can't hide a broken one)."""

    key: Key
    line: int
    call: Call | None = None
    # How the code names it, which decides what a missing one raises: `import a.b` and the module of a `from` import
    # (ModuleNotFoundError), a name imported from one (ImportError), an attribute (AttributeError), or a name bound
    # earlier, whose import is what fails.
    how: Literal["module", "import", "attribute", "name"] = "name"
    guards: tuple[Guard, ...] = ()
    bound: tuple[Guard, ...] = ()  # the guards the name it goes through was bound under, elsewhere
    in_function: bool = False  # it runs when something calls it, not when the module is imported


@dataclass
class Uses:
    sites: list[Site] = field(default_factory=list)
    # `from <module> import *`, with its line: the names it brings aren't read (DT-CORE-109).
    stars: list[tuple[str, int]] = field(default_factory=list)

    @property
    def paths(self) -> dict[str, list[str]]:
        """Each dotted path used, with every keyword argument passed to it."""
        return {k: v for k, v in self._kwargs().items() if isinstance(k, str)}

    @property
    def members(self) -> dict[tuple[str, str], list[str]]:
        """Each attribute read off a built object, with every keyword argument passed to it, if called."""
        return {k: v for k, v in self._kwargs().items() if isinstance(k, tuple)}

    def _kwargs(self) -> dict[Key, list[str]]:
        out: dict[Key, dict[str, None]] = {}
        for s in self.sites:
            out.setdefault(s.key, {}).update(dict.fromkeys(s.call.kwargs if s.call else ()))
        return {k: list(v) for k, v in out.items()}

    def calls(self) -> dict[Key, list[Call]]:
        """The distinct ways each path (or member) is called, in order."""
        out: dict[Key, dict[Call, None]] = {}
        for s in self.sites:
            if s.call is not None:
                out.setdefault(s.key, {})[s.call] = None
        return {k: list(v) for k, v in out.items()}


def _within(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == r or path.startswith(r + ".") for r in roots)


def _toward(path: str, roots: tuple[str, ...]) -> bool:
    """Whether `path` is the package's or a namespace on the way to it: `import google.genai` binds `google`, which
    leads to google-genai, but `google.auth` is another distribution's (DT-CORE-85)."""
    return _within(path, roots) or any(r.startswith(path + ".") for r in roots)


# The exceptions a use of a package that isn't there, or doesn't take these arguments, raises. A handler that names one
# is written for that; `except Exception` around ordinary code isn't, and what it swallows is still broken.
FAILURES = {"ImportError", "ModuleNotFoundError", "AttributeError", "TypeError"}
ANY = "*"  # a handler of every exception, around a body that only imports and names things
_VERSION_NAMES = {"__version__", "__version_info__", "version", "version_info", "VERSION"}
_PARSERS = {
    "Version",
    "parse",
    "LooseVersion",
    "StrictVersion",
    "tuple",
    "int",
    "float",
    "str",
    "bool",
    "map",
    "any",
    "all",
}
_LOOKS_INSIDE = {"hasattr", "getattr", "dir", "vars", "signature", "getfullargspec", "find_spec"}
_ABOUT_VERSION = re.compile(r"(?<!api_)version|(?:^|_)(?:v|gt|ge|gte|lt|le|lte|eq)?\d+(?=_|$)")


@dataclass(frozen=True)
class _Ref:
    """A package path a local name stands for, and the guards it was bound under."""

    path: str
    guards: tuple[Guard, ...] = ()


_Names = dict[str, tuple[_Ref, ...]]


def _either(a: _Names, b: _Names) -> _Names:
    """What each name may stand for after two ways through the code."""
    return {k: tuple(dict.fromkeys((*a.get(k, ()), *b.get(k, ())))) for k in {**a, **b}}


def _name_of(node: ast.expr | None) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _leaves(body: list[ast.stmt]) -> bool:
    return bool(body) and isinstance(body[-1], ast.Return | ast.Continue | ast.Break)


def _gives_up(body: list[ast.stmt] | ast.expr) -> bool:
    """Whether a handler (or a branch) ends by raising or exiting: a failure it caught still stops the program."""
    last = body[-1] if isinstance(body, list) and body else None
    call = last.value if isinstance(last, ast.Expr) else None
    return isinstance(last, ast.Raise) or (
        isinstance(call, ast.Call) and _name_of(call.func) in {"exit", "_exit", "quit", "abort"}
    )


def _only_names(body: list[ast.stmt]) -> bool:
    """Whether a `try` body only imports and names things, so any exception it catches is about those names."""
    return all(
        isinstance(s, ast.Import | ast.ImportFrom | ast.Pass)
        or (isinstance(s, ast.Assign) and not any(isinstance(n, ast.Call) for n in ast.walk(s.value)))
        for s in body
    )


def _catches(kind: ast.expr | None, body: list[ast.stmt]) -> set[str]:
    kinds = kind.elts if isinstance(kind, ast.Tuple) else [kind]
    names = {"BaseException" if k is None else _name_of(k) for k in kinds}
    if names & {"Exception", "BaseException"} and _only_names(body):
        return {ANY}
    return names & FAILURES


def _given(body: list[ast.stmt]) -> set[str]:
    """The names a handler gives another meaning: an import, a definition, or anything but a constant."""
    out: set[str] = set()
    for node in (n for s in body for n in ast.walk(s)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            out |= {a.asname or a.name for a in node.names}
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out.add(node.name)
        elif isinstance(node, ast.Assign) and not isinstance(node.value, ast.Constant):
            out |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return out


def _constants(body: Iterable[ast.stmt]) -> set[str]:
    return {
        t.id
        for s in body
        if isinstance(s, ast.Assign) and isinstance(s.value, ast.Constant)
        for t in s.targets
        if isinstance(t, ast.Name)
    }


def _targets(node: ast.AST | None) -> set[str]:
    """The names an assignment target binds: `a`, `(a, *b)`; not `a.b` or `a[0]`."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Tuple | ast.List):
        return set().union(*map(_targets, node.elts))
    return _targets(node.value) if isinstance(node, ast.Starred) else set()


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _own_names(body: Iterable[ast.AST]) -> tuple[set[str], set[str]]:
    """(the names a function or class body binds in its own scope, those it says are another scope's)."""
    bound: set[str] = set()
    declared: set[str] = set()
    stack = [(n, False) for n in body]
    while stack:
        node, inner = stack.pop()  # inner: in a comprehension, where only `:=` binds outside it
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(node.name)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Global | ast.Nonlocal):
            declared |= set(node.names)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            bound |= {a.asname or a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.NamedExpr):
            bound |= _targets(node.target)
        elif isinstance(node, ast.Name) and not inner and not isinstance(node.ctx, ast.Load):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            bound.add(node.name)
        inner = inner or isinstance(node, _COMPREHENSIONS)
        stack += [(child, inner) for child in ast.iter_child_nodes(node)]
    return bound - declared, declared


class _Reader(ast.NodeVisitor):
    def __init__(self, roots: tuple[str, ...], package: str | None = None) -> None:
        self.roots = roots
        self.known_as = {_plain(n) for n in (*roots, package or roots[0])}
        self.bound: _Names = {}  # local name -> the package paths it may name
        self.built: _Names = {}  # local name -> the package paths that may have been called to build it
        self.flags: dict[str, Guard] = {}  # local name -> what a test of it asks
        self.guards: tuple[Guard, ...] = ()
        self.attempts: tuple[Attempt, ...] = ()
        self.in_function = False
        # In a class body, what the names it binds were outside it, which is what its methods see (DT-CORE-109).
        self.outside: tuple[_Names, _Names, dict[str, Guard]] | None = None
        self.uses = Uses()

    # ---------------------------------------------------------------------------------- what a name stands for
    def _forget(self, *names: str) -> None:
        """These names are something else from here on."""
        for name in names:
            for known in (self.bound, self.built, self.flags):
                known.pop(name, None)

    def _state(self) -> tuple[_Names, _Names, dict[str, Guard]]:
        return dict(self.bound), dict(self.built), dict(self.flags)

    @contextmanager
    def _scope(self, own: set[str], shared: set[str] = frozenset(), function: bool = True) -> Iterator[None]:
        """Code whose names `own` are its own (DT-CORE-109): a list called `out` in one function isn't the DataFrame
        another one calls that. A name it declares `global` or `nonlocal` (`shared`) goes on outside it."""
        before, outside = self._state(), self.outside
        if function and outside is not None:  # a method doesn't see the names of its class's body
            self.bound, self.built, self.flags = map(dict, outside)
            self.outside = None
        self._forget(*own)
        yield
        after = self._state()
        self.bound, self.built, self.flags = before
        self.outside = outside
        for name in shared:
            self._forget(name)
            for known, new in zip((self.bound, self.built, self.flags), after, strict=True):
                if name in new:
                    known[name] = new[name]

    # ------------------------------------------------------------------------------------------- recording uses
    def _use(self, key: Key, node: ast.stmt | ast.expr, how, bound: tuple[Guard, ...] = ()) -> None:
        call = self._call(node) if isinstance(node, ast.Call) else None
        elsewhere = tuple(g for g in bound if g not in self.guards)
        site = Site(key, node.lineno, call, how, self.guards, elsewhere, self.in_function)
        self.uses.sites.append(site)
        for attempt in self.attempts:
            attempt.sites.append(site)

    @staticmethod
    def _call(node: ast.Call) -> Call:
        spread = any(isinstance(a, ast.Starred) for a in node.args) or any(
            k.arg is None for k in node.keywords
        )
        kwargs = tuple(k.arg for k in node.keywords if k.arg is not None)
        return Call(None if spread else len(node.args), kwargs)

    def _ref(self, path: str, guards: tuple[Guard, ...] = ()) -> _Ref:
        return _Ref(path, tuple(dict.fromkeys((*guards, *self.guards))))

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if not _within(a.name, self.roots):
                first = a.name.split(".")[0]
                if a.asname or not _toward(
                    first, self.roots
                ):  # `import google.auth` leaves `google` as it is
                    self._forget(a.asname or first)
                continue
            self._use(a.name, node, "module")
            path = a.name if a.asname else a.name.split(".")[0]
            self.bound[a.asname or path] = (self._ref(path),)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not node.module:
            self._forget(*(a.asname or a.name for a in node.names))
            return
        if _within(node.module, self.roots):
            # The module itself is a use too: `from langchain.llms import OpenAI` fails when `langchain.llms` is gone,
            # and that is the line to fix (DT-CORE-69).
            self._use(node.module, node, "module")
        for a in node.names:
            if a.name == "*":
                if _within(node.module, self.roots):
                    self.uses.stars.append((node.module, node.lineno))
                continue
            path = f"{node.module}.{a.name}"
            # `from google import genai` imports the package `google.genai` from a namespace it doesn't own.
            if not _within(path, self.roots):
                self._forget(a.asname or a.name)
                continue
            self._use(path, node, "import")
            self.bound[a.asname or a.name] = (self._ref(path),)

    def _paths(self, node: ast.expr) -> tuple[_Ref, ...]:
        """The paths an expression may name: a bound name, or an attribute chain off one, while it stays toward the
        package (`google`, `google.genai.Client`; not `google.auth`)."""
        if isinstance(node, ast.Name):
            return self.bound.get(node.id, ())
        if isinstance(node, ast.Attribute):
            refs = (_Ref(f"{r.path}.{node.attr}", r.guards) for r in self._paths(node.value))
            return tuple(r for r in refs if _toward(r.path, self.roots))
        return ()

    def _own(self, node: ast.expr) -> tuple[_Ref, ...]:
        """The package paths an expression may name; none for a namespace it shares (`google` alone)."""
        return tuple(r for r in self._paths(node) if _within(r.path, self.roots))

    def _built_by(self, node: ast.expr) -> tuple[_Ref, ...]:
        """The package paths called to build the object an expression names: `client` or `httpx.Client()`."""
        if isinstance(node, ast.Name):
            return self.built.get(node.id, ())
        if isinstance(node, ast.Call):
            return self._own(node.func)
        return ()

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        self._assign(node.targets, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if node.value is None:  # `client: httpx.Client` alone binds nothing
            return
        self._assign([node.target], node.value)
        if isinstance(node.target, ast.Name) and node.target.id not in self.built:
            self._annotated(node.target.id, node.annotation)

    def _annotated(self, name: str, annotation: ast.expr | None) -> None:
        """A name the code says is one of the package's objects: `def check(client: httpx.Client)`."""
        kind = annotation
        if isinstance(kind, ast.Constant) and isinstance(kind.value, str):
            try:
                kind = ast.parse(kind.value, mode="eval").body
            except (SyntaxError, ValueError):
                return
        if isinstance(kind, ast.Subscript) and _name_of(kind.value) == "Optional":
            kind = kind.slice
        elif isinstance(kind, ast.BinOp) and isinstance(kind.op, ast.BitOr):
            sides = [
                s for s in (kind.left, kind.right) if not (isinstance(s, ast.Constant) and s.value is None)
            ]
            kind = sides[0] if len(sides) == 1 else None
        if isinstance(kind, ast.Name | ast.Attribute) and (refs := self._own(kind)):
            self.built[name] = tuple(self._ref(r.path, r.guards) for r in refs)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.generic_visit(node)
        self._assign([node.target], node.value)

    def _assign(self, targets: list[ast.expr], value: ast.expr) -> None:
        built = self._own(value.func) if isinstance(value, ast.Call) else ()
        named = self._paths(value)
        asked = self._asks(value)
        for target in targets:
            self._forget(*_targets(target))
            if isinstance(target, ast.Name):
                if built:
                    self.built[target.id] = tuple(self._ref(r.path, r.guards) for r in built)
                elif named:  # an alias: `Client = httpx.Client`
                    self.bound[target.id] = tuple(self._ref(r.path, r.guards) for r in named)
                if asked is not None:
                    self.flags[target.id] = asked  # `PYDANTIC_V2 = pydantic.VERSION.startswith("2.")`

    def visit_Delete(self, node: ast.Delete) -> None:
        self.generic_visit(node)
        self._forget(*(name for t in node.targets for name in _targets(t)))

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        self._forget(*_targets(node.target))
        self._block(node.body)
        self._block(node.orelse)

    visit_AsyncFor = visit_For

    def visit_MatchAs(self, node: ast.MatchAs | ast.MatchStar) -> None:
        self.generic_visit(node)
        if node.name:
            self._forget(node.name)

    visit_MatchStar = visit_MatchAs

    def _comprehension(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        self.visit(node.generators[0].iter)  # read outside it: `[c for c in c.items()]`
        own = {name for g in node.generators for name in _targets(g.target)}
        before = self._state()
        self._forget(*own)
        for i, g in enumerate(node.generators):
            for part in ([g.iter] if i else []) + [g.target, *g.ifs]:
                self.visit(part)
        for part in (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,):
            self.visit(part)
        for known, old in zip((self.bound, self.built, self.flags), before, strict=True):
            for name in own:
                known.pop(name, None)
                if name in old:
                    known[name] = old[name]

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if refs := self._own(func):
            for r in refs:  # the name called is part of the call, not another use
                self._use(r.path, node, "attribute" if isinstance(func, ast.Attribute) else "name", r.guards)
        elif isinstance(func, ast.Attribute) and (built := self._built_by(func.value)):
            for r in built:
                self._use((r.path, func.attr), node, "attribute", r.guards)
            self.visit(func.value)
        else:
            self.visit(func)
        for part in (*node.args, *node.keywords):
            self.visit(part)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            if refs := self._own(node):
                for r in refs:
                    self._use(r.path, node, "attribute", r.guards)
                return  # its parts are part of the path
            for r in self._built_by(node.value):
                self._use((r.path, node.attr), node, "attribute", r.guards)
        self.generic_visit(node)

    # ------------------------------------------------------------------------------------------ what guards a use
    @contextmanager
    def _under(self, *guards: Guard | None) -> Iterator[None]:
        before = self.guards
        self.guards = (*before, *(g for g in guards if g is not None))
        yield
        self.guards = before

    def _names(self) -> tuple[_Names, _Names]:
        return dict(self.bound), dict(self.built)

    def _join(self, *ways: tuple[_Names, _Names]) -> None:
        """Go on with what each name may stand for after any of these ways through the code."""
        self.bound, self.built = ways[0]
        for bound, built in ways[1:]:
            self.bound, self.built = _either(self.bound, bound), _either(self.built, built)

    def _block(self, body: list[ast.stmt]) -> None:
        """Statements in order. After `if <a test of the version>: return ...`, the rest runs under that test too."""
        before = self.guards
        for node in body:
            self.visit(node)
            leaves = isinstance(node, ast.If) and _leaves(node.body) != _leaves(node.orelse)
            if leaves and (guard := self._asks(node.test)) is not None:
                self.guards = (*self.guards, guard)
        self.guards = before

    def generic_visit(self, node: ast.AST) -> None:
        for name, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                self.visit(value)
            elif isinstance(value, list):
                if name in ("body", "orelse"):
                    self._block(value)
                else:
                    for item in value:
                        if isinstance(item, ast.AST):
                            self.visit(item)

    def _attempt(self, body: list[ast.stmt], handled: set[str]) -> Attempt:
        attempt, outer = Attempt(), self.attempts
        self.attempts = (*outer, attempt)
        with self._under(Guard("caught", attempt, frozenset(handled))):
            self._block(body)
        self.attempts = outer
        return attempt

    def visit_Try(self, node: ast.Try) -> None:
        handlers: list[tuple[ast.ExceptHandler, set[str]]] = []
        named: set[str] = set()
        for h in node.handlers:  # the first handler that names an exception takes it
            handlers.append((h, _catches(h.type, node.body) - named))
            named |= handlers[-1][1]
        handled = {name for h, names in handlers if not _gives_up(h.body) for name in names}
        start = self._names()
        attempt = self._attempt(node.body, handled)
        after = self._names()
        bound_here = {
            k for old, new in zip(start, after, strict=True) for k, refs in new.items() if old.get(k) != refs
        }
        ways = []
        for h, names in handlers:
            self.bound, self.built = dict(after[0]), dict(after[1])
            if h.type is not None:
                self.visit(h.type)
            if h.name:
                self._forget(h.name)
            uses = len(self.uses.sites)
            with self._under(Guard("fallback", attempt, frozenset(names)) if names else None):
                self._block(h.body)
            if not _gives_up(h.body) and not _leaves(h.body):
                ways.append(self._names())
            if names:
                attempt.replaced |= len(self.uses.sites) > uses or bool(_given(h.body) & bound_here)
                for flag in _constants(h.body) & _constants([*node.body, *node.orelse]):
                    self.flags[flag] = Guard("flag", attempt, frozenset(names))
        self.bound, self.built = after
        self._block(node.orelse)
        self._join(self._names(), *ways)  # the names the body bound stay, whatever a handler does with them
        self._block(node.finalbody)

    visit_TryStar = visit_Try

    def visit_With(self, node: ast.With) -> None:
        suppressed: set[str] = set()
        for item in node.items:
            call = item.context_expr
            self.visit(item)
            self._forget(*_targets(item.optional_vars))
            if isinstance(call, ast.Call):
                if isinstance(item.optional_vars, ast.Name) and (built := self._own(call.func)):
                    self.built[item.optional_vars.id] = tuple(self._ref(r.path, r.guards) for r in built)
                if _name_of(call.func) == "suppress":
                    suppressed |= {name for a in call.args for name in _catches(a, node.body)}
        if suppressed:
            self._attempt(node.body, suppressed)
        else:
            self._block(node.body)

    visit_AsyncWith = visit_With

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        then, other = self._branches(node)
        start = self._names()
        with self._under(then):
            self._block(node.body)
        ways = [] if _leaves(node.body) else [self._names()]
        self.bound, self.built = start
        with self._under(other):
            self._block(node.orelse)
        if not _leaves(node.orelse) or not ways:
            ways.append(self._names())
        self._join(*ways)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self.visit(node.test)
        for branch, guard in zip((node.body, node.orelse), self._branches(node), strict=True):
            with self._under(guard):
                self.visit(branch)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """A function's body runs when it is called, so a `try` around its definition catches nothing in it. A
        decorator that asks for the version (`skipif(np.__version__ >= "2")`) guards all of it."""
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        skipped = next((g for d in node.decorator_list if (g := self._skips(d)) is not None), None)
        self._forget(node.name)
        own, shared = _own_names(node.body)
        a = node.args
        with self._later(), self._scope(own | self._parameters(a), shared), self._under(skipped):
            for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs):
                self._annotated(arg.arg, arg.annotation)
            self._block(node.body)

    visit_AsyncFunctionDef = visit_FunctionDef

    @staticmethod
    def _parameters(args: ast.arguments) -> set[str]:
        every = (*args.posonlyargs, *args.args, args.vararg, *args.kwonlyargs, args.kwarg)
        return {a.arg for a in every if a is not None}

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)
        with self._later(), self._scope(self._parameters(node.args)):
            self.visit(node.body)

    @contextmanager
    def _later(self) -> Iterator[None]:
        """Code that runs outside the `try` it is written in."""
        before = self.guards, self.attempts, self.in_function
        self.guards, self.attempts = tuple(g for g in self.guards if g.kind != "caught"), ()
        self.in_function = True
        yield
        self.guards, self.attempts, self.in_function = before

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        skipped = next((g for d in node.decorator_list if (g := self._skips(d)) is not None), None)
        _, shared = _own_names(node.body)
        state = self._state()
        with self._under(skipped), self._scope(set(), shared, function=False):
            self.outside = state
            self.generic_visit(node)
        self._forget(node.name)

    def _skips(self, decorator: ast.expr) -> Guard | None:
        if isinstance(decorator, ast.Call) and "skip" in _name_of(decorator.func).lower():
            return next((g for a in decorator.args if (g := self._asks(a)) is not None), None)
        return None

    def _branches(self, node: ast.If | ast.IfExp) -> tuple[Guard | None, Guard | None]:
        """What guards each side of an `if`."""
        test, positive = node.test, True
        while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            test, positive = test.operand, not positive
        if _name_of(test) == "TYPE_CHECKING":
            return (Guard("types"), None) if positive else (None, Guard("types"))
        guard = self._asks(test)
        # `if version < X: raise ...`, `else:`: a minimum version, so the other side is what runs.
        return None if _gives_up(node.orelse) else guard, None if _gives_up(node.body) else guard

    def _asks(self, test: ast.expr) -> Guard | None:
        """The guard a test gives when it asks which version of the package is installed, or what that version has
        (`hasattr(np, "float_")`, `if OldName is None`); None for any other test, Python's version included."""
        parts: list[ast.expr | None] = []
        if isinstance(test, ast.Name | ast.Attribute):
            if isinstance(test, ast.Name) and test.id in self.flags:
                return self.flags[test.id]
            refs = self._own(test)
            if any(r.path.rpartition(".")[2] in _VERSION_NAMES for r in refs) or self._told(_name_of(test)):
                return Guard("condition")
            for g in (g for r in refs if isinstance(test, ast.Name) for g in r.guards):
                if (
                    g.kind == "caught"
                ):  # `Old` after `try: from httpx import Old`, `except ImportError: Old = None`
                    return Guard("flag", g.attempt, g.catches)
            parts = [test.value] if isinstance(test, ast.Attribute) and not refs else []
        elif isinstance(test, ast.Compare):
            parts = [test.left, *test.comparators]
        elif isinstance(test, ast.BoolOp):
            parts = [*test.values]
        elif isinstance(test, ast.UnaryOp):
            parts = [test.operand]
        elif isinstance(test, ast.Subscript):
            parts = [test.value]
        elif isinstance(test, ast.Tuple | ast.List):
            parts = [*test.elts]
        elif isinstance(test, ast.GeneratorExp | ast.ListComp):
            parts = [g.iter for g in test.generators]
        elif isinstance(test, ast.Call):
            name = _name_of(test.func)
            named = any(
                isinstance(a, ast.Constant) and _plain(str(a.value)) in self.known_as for a in test.args
            )
            looked = test.args[0] if test.args and name in _LOOKS_INSIDE else None
            if ("version" in name.lower() or name in {"distribution", "find_spec"}) and named:
                return Guard("condition")
            if looked is not None and (self._own(looked) or self._built_by(looked)):
                return Guard("condition")
            parts = [test.func.value] if isinstance(test.func, ast.Attribute) else []
            if name in _PARSERS or "version" in name.lower():
                parts += test.args
        return next((g for p in parts if p is not None and (g := self._asks(p)) is not None), None)

    def _told(self, name: str) -> bool:
        """Whether a name says it is about the package's version: `PYDANTIC_V2`, `np_version`, `SKLEARN_LT_1_2`."""
        words = name.lower().strip("_")
        aliases = {k.lower() for k, refs in self.bound.items() if any(r.path in self.roots for r in refs)}
        for known in sorted(aliases | {k.replace("-", "_") for k in self.known_as}, key=len, reverse=True):
            if m := re.search(rf"(?:^|_){re.escape(known)}(?=_|\d|v\d|$)", words):
                rest = words[: m.start()] + "_" + words[m.end() :]
                return _ABOUT_VERSION.search(rest) is not None
        return False


def _plain(name: str) -> str:
    """A package name as it is compared: `scikit_learn>=1.2` is `scikit-learn`."""
    return re.split(r"[^\w.-]", name.strip())[0].lower().replace("_", "-")


def uses_in(
    code: str, roots: tuple[str, ...], limit: int | None = MAX_CODE_CHARS, package: str | None = None
) -> Uses | None:
    """What `code` uses from the package whose import names are `roots` (`package`: its name on PyPI, which a version
    check may ask for); None when it doesn't parse, or nests deeper than Python lets the reader follow (a few hundred
    terms of `'a' + 'a' + ...`, DT-CORE-80). `limit` caps the characters read (None: all of it, for a project's own
    files). A leading byte-order mark is no code (DT-CORE-81)."""
    code = code.removeprefix("\ufeff")
    try:
        tree = ast.parse(code if limit is None else code[:limit])
        reader = _Reader(roots, package)
        if any(root.partition(".")[0] in code for root in roots):  # else nothing in it can use the package
            reader.visit(tree)
    except (
        SyntaxError,
        ValueError,
        RecursionError,
        MemoryError,
    ):  # MemoryError: the parser's own stack overflowed
        return None
    return reader.uses
