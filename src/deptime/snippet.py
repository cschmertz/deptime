"""The names a code snippet uses from one package, for `check_symbols(code=...)` (DT-CORE-07).

Read with `ast`, never run. What counts: the package's modules and names it imports, the attribute chains it reads
off them (`np.linalg.norm`), the keyword arguments of each call to one (`httpx.Client(timeout=5)`), and the attributes
it reads off an object it builds by calling one (`client = httpx.Client()` then `client.get(...)`), which only count
once the index shows the call builds a class (`query.py`).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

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


@dataclass(frozen=True)
class Site:
    """One use of the package in the code: what, on which line, and what it passes when it is a call (DT-CORE-98:
    each call is judged by itself, so a correct one can't hide a broken one)."""

    key: Key
    line: int
    call: Call | None = None


@dataclass
class Uses:
    sites: list[Site] = field(default_factory=list)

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


class _Reader(ast.NodeVisitor):
    def __init__(self, roots: tuple[str, ...]) -> None:
        self.roots = roots
        self.bound: dict[str, str] = {}  # local name -> the package path it names
        self.built: dict[str, str] = {}  # local name -> the package path called to build it
        self.uses = Uses()

    def _use(self, key: Key, node: ast.stmt | ast.expr) -> None:
        self.uses.sites.append(
            Site(key, node.lineno, self._call(node) if isinstance(node, ast.Call) else None)
        )

    @staticmethod
    def _call(node: ast.Call) -> Call:
        spread = any(isinstance(a, ast.Starred) for a in node.args) or any(
            k.arg is None for k in node.keywords
        )
        kwargs = tuple(k.arg for k in node.keywords if k.arg is not None)
        return Call(None if spread else len(node.args), kwargs)

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if not _within(a.name, self.roots):
                continue
            self._use(a.name, node)
            if a.asname:
                self.bound[a.asname] = a.name
            else:
                top = a.name.split(".")[0]
                self.bound[top] = top

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not node.module:
            return
        if _within(node.module, self.roots):
            # The module itself is a use too: `from langchain.llms import OpenAI` fails when `langchain.llms` is gone,
            # and that is the line to fix (DT-CORE-69).
            self._use(node.module, node)
        for a in node.names:
            if a.name == "*":
                continue
            path = f"{node.module}.{a.name}"
            # `from google import genai` imports the package `google.genai` from a namespace it doesn't own.
            if not _within(path, self.roots):
                continue
            self._use(path, node)
            self.bound[a.asname or a.name] = path

    def _path(self, node: ast.expr) -> str | None:
        """The path an expression names: a bound name, or an attribute chain off one, while it stays toward the
        package (`google`, `google.genai.Client`; not `google.auth`)."""
        if isinstance(node, ast.Name):
            return self.bound.get(node.id)
        if isinstance(node, ast.Attribute):
            base = self._path(node.value)
            path = f"{base}.{node.attr}" if base else None
            return path if path and _toward(path, self.roots) else None
        return None

    def _own(self, node: ast.expr) -> str | None:
        """The package path an expression names; None for a namespace it shares (`google` alone)."""
        path = self._path(node)
        return path if path and _within(path, self.roots) else None

    def _built_by(self, node: ast.expr) -> str | None:
        """The package path called to build the object an expression names: `client` or `httpx.Client()`."""
        if isinstance(node, ast.Name):
            return self.built.get(node.id)
        if isinstance(node, ast.Call):
            return self._own(node.func)
        return None

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        built = self._own(node.value.func) if isinstance(node.value, ast.Call) else None
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.bound.pop(target.id, None)
                self.built.pop(target.id, None)
                if built:
                    self.built[target.id] = built
                elif (path := self._path(node.value)) is not None:
                    self.bound[target.id] = path  # an alias: `Client = httpx.Client`

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if (
                isinstance(item.optional_vars, ast.Name)
                and isinstance(item.context_expr, ast.Call)
                and (built := self._own(item.context_expr.func)) is not None
            ):
                self.built[item.optional_vars.id] = built
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if (path := self._own(func)) is not None:
            self._use(path, node)  # the name called is part of the call, not another use
        elif isinstance(func, ast.Attribute) and (built := self._built_by(func.value)):
            self._use((built, func.attr), node)
            self.visit(func.value)
        else:
            self.visit(func)
        for part in (*node.args, *node.keywords):
            self.visit(part)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            path = self._own(node)
            if path is not None:
                self._use(path, node)
                return  # its parts are part of the path
            if built := self._built_by(node.value):
                self._use((built, node.attr), node)
        self.generic_visit(node)


def uses_in(code: str, roots: tuple[str, ...], limit: int | None = MAX_CODE_CHARS) -> Uses | None:
    """What `code` uses from the package whose import names are `roots`; None when it doesn't parse, or nests deeper
    than Python lets the reader follow (a few hundred terms of `'a' + 'a' + ...`, DT-CORE-80). `limit` caps the
    characters read (None: all of it, for a project's own files). A leading byte-order mark is no code (DT-CORE-81)."""
    code = code.removeprefix("\ufeff")
    try:
        tree = ast.parse(code if limit is None else code[:limit])
        reader = _Reader(roots)
        reader.visit(tree)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return reader.uses
