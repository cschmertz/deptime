"""Where a module binds names its source doesn't spell out (DT-DATA-108), read with `ast`: nothing is run (ADR 0002).

protobuf's generated modules hand `globals()` to a builder, matplotlib's `cm` copies its colormaps in with
`globals().update(...)`, scikit-learn sets `HalvingGridSearchCV` on `sklearn.model_selection` from another module.
griffe lists none of these, so such a name read "gone" or "never seen". Only what runs when the module is imported
counts: its top level, through `if`, `for`, `try` and `with`, and the functions of the package it calls there. A loop
over names written out, a constant key, and code that only reads the namespace aren't findings."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field

# Text a module needs for any of this to apply, so the others aren't parsed.
MAY_BIND_RE = re.compile(
    r"\b(?:globals|locals|vars|setattr|exec)\s*\(|\b__dict__\b|\b__all__\s*\.\s*append\b"
)
# Every one of transformers' lazy packages has this, and nothing else of the kind.
FILE_LOOKUP_RE = re.compile(r"""globals\(\)\[["']__file__["']\]""")
TYPE_CHECKING = frozenset({"TYPE_CHECKING", "typing.TYPE_CHECKING"})
MAX_CALL_DEPTH = 2  # functions followed from the top level
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_NOT_RUN = (*_FUNCTIONS, ast.ClassDef, ast.Lambda)
_ITERATED = frozenset({"list", "tuple", "set", "frozenset", "sorted", "iter", "reversed"})
_FILLS = frozenset(
    {"add", "append", "extend", "insert", "setdefault", "update"}
)  # methods that add to a container

# What a loop variable, or a function's parameter, can hold: the strings written out, or None when they aren't.
Values = Mapping[str, frozenset[str] | None]


@dataclass
class RuntimeNames:
    """What one module's source shows. `binds`: it binds names in itself that aren't written out. `sets`: the names it
    sets on another object, by the dotted path the object is imported from; None when they aren't written out.
    `optional`: names it adds to its `__all__` only under a condition (instructor's `from_groq`). `generated`: it
    hands its namespace to another distribution's code to fill, as protobuf's modules do; a stub file, if the package
    ships one, lists what that makes."""

    binds: bool = False
    generated: bool = False
    sets: dict[str, frozenset[str] | None] = field(default_factory=dict)
    optional: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Outside:
    """A function that isn't the package's: `reads_only` when it is the standard library's or a builtin."""

    reads_only: bool


def may_bind(text: str) -> bool:
    return MAY_BIND_RE.search(FILE_LOOKUP_RE.sub("", text)) is not None


def read(
    tree: ast.Module,
    bound: Mapping[str, str],
    function: Callable[[str], ast.FunctionDef | Outside | None],
) -> RuntimeNames:
    """Read one module. `bound`: the dotted path each of its imports binds a name to. `function`: the function at a
    dotted path, `Outside` when another distribution has it, None when it can't be found."""
    reader = _Reader(tree, bound, function)
    for st in tree.body:
        reader.visit(st, {})
    return RuntimeNames(reader.binds, reader.generated, reader.sets, frozenset(reader.optional))


class _Reader:
    def __init__(
        self,
        tree: ast.Module,
        bound: Mapping[str, str],
        function: Callable[[str], ast.FunctionDef | Outside | None],
    ) -> None:
        self.bound = bound
        self.function = function
        self.functions = {st.name: st for st in tree.body if isinstance(st, ast.FunctionDef)}
        self.namespaces: set[str] = set()  # names bound to the module's `globals()`
        self.selves: set[str] = set()  # names bound to `sys.modules[__name__]`
        self.lists: dict[str, frozenset[str]] = {}  # names bound to strings written out, and only those
        self.depth = 0
        self.own = True  # `globals()` is the module's own: not in a function another module defines
        self.active: set[str] = set()
        self.binds = self.generated = False
        self.sets: dict[str, frozenset[str] | None] = {}
        self.optional: set[str] = set()

    # -------------------------------------------------------------- what an expression is
    def _is_self(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.selves
        return self.own and isinstance(node, ast.Subscript) and ast.unparse(node) == "sys.modules[__name__]"

    def _is_namespace(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.namespaces
        if isinstance(node, ast.Attribute):
            return node.attr == "__dict__" and self._is_self(node.value)
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)) or node.keywords:
            return False
        if node.func.id == "vars" and len(node.args) == 1:
            return self._is_self(node.args[0])
        if node.args or not self.own:
            return False
        return node.func.id == "globals" or (node.func.id in ("locals", "vars") and not self.depth)

    def _path(self, node: ast.expr) -> str | None:
        """The dotted path a name, or an attribute of one, was imported from."""
        if isinstance(node, ast.Name):
            return self.bound.get(node.id)
        if isinstance(node, ast.Attribute) and (owner := self._path(node.value)) is not None:
            return f"{owner}.{node.attr}"
        return None

    def _strings(self, node: ast.expr) -> frozenset[str] | None:
        """The strings an iterable written out holds, or the first of each row, or a mapping's keys. None for an empty
        one, which is there to be filled."""
        if isinstance(node, ast.Name):
            return self.lists.get(node.id)
        if isinstance(node, ast.Dict):
            items: list[ast.expr | None] = list(node.keys)
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            items = [e.elts[0] if isinstance(e, ast.Tuple) and e.elts else e for e in node.elts]
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ("items", "keys") and not node.args:
                return self._strings(func.value)
            if isinstance(func, ast.Name) and func.id in _ITERATED and len(node.args) == 1:
                return self._strings(node.args[0])
            return None
        else:
            return None
        if not items or not all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in items):
            return None
        return frozenset(e.value for e in items)  # type: ignore[union-attr, misc]

    def _key(self, node: ast.expr, values: Values) -> frozenset[str] | None:
        """The names a key can be, None when the source doesn't say. A key built from constants, or from values that
        are written out, is spelled out though not worked out here: no names, and not None."""
        if isinstance(node, ast.Constant):
            return frozenset({node.value}) if isinstance(node.value, str) else frozenset()
        if isinstance(node, ast.Name):
            return values.get(node.id, self.lists.get(node.id))
        used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        return frozenset() if all(values.get(n) is not None for n in used) else None

    # -------------------------------------------------------------- the walk
    def visit(self, node: ast.AST, values: Values) -> None:
        if isinstance(node, _NOT_RUN):
            return
        if isinstance(node, ast.If) and ast.unparse(node.test) in TYPE_CHECKING:
            for st in node.orelse:
                self.visit(st, values)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self.visit(node.iter, values)
            inner = {**values, **self._loop(node)}
            for st in [*node.body, *node.orelse]:
                self.visit(st, inner)
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            self._assign(node, values)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            self.lists.pop(node.target.id, None)
        elif isinstance(node, ast.Call):
            self._call(node, values)
        for child in ast.iter_child_nodes(node):
            self.visit(child, values)

    def _loop(self, node: ast.For | ast.AsyncFor) -> dict[str, frozenset[str] | None]:
        targets = node.target.elts if isinstance(node.target, (ast.Tuple, ast.List)) else [node.target]
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        out: dict[str, frozenset[str] | None] = dict.fromkeys(names)
        if isinstance(targets[0], ast.Name):
            out[targets[0].id] = self._strings(node.iter)
        return out

    def _assign(self, node: ast.Assign | ast.AnnAssign, values: Values) -> None:
        assert node.value is not None
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Subscript):
                if self._is_namespace(target.value):
                    self.binds |= self._key(target.slice, values) is None
                elif isinstance(target.value, ast.Name):
                    self.lists.pop(target.value.id, None)
            if not isinstance(target, ast.Name):
                continue
            for names, held in (
                (self.namespaces, self._is_namespace(node.value)),
                (self.selves, self._is_self(node.value)),
            ):
                (names.add if held else names.discard)(target.id)
            strings = self._strings(node.value)
            if strings is None:
                self.lists.pop(target.id, None)
            else:
                self.lists[target.id] = strings

    def _call(self, node: ast.Call, values: Values) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else None
        if name == "setattr" and len(node.args) == 3:
            self._set(node.args[0], self._key(node.args[1], values))
            return
        if name == "exec" and node.args:
            into = node.args[1] if len(node.args) > 1 else None
            into = next((k.value for k in node.keywords if k.arg == "globals"), into)
            if isinstance(into, ast.Name):
                self.lists.pop(into.id, None)
            if not isinstance(node.args[0], ast.Constant):
                self.binds |= self.own if into is None else self._is_namespace(into)
            return
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.attr in _FILLS:
            self.lists.pop(func.value.id, None)
        if isinstance(func, ast.Attribute) and self._is_namespace(func.value):
            if func.attr == "update":
                spelled = all(self._strings(a) is not None for a in node.args)
                self.binds |= not spelled or any(k.arg is None for k in node.keywords)
            elif func.attr in ("setdefault", "__setitem__") and node.args:
                self.binds |= self._key(node.args[0], values) is None
            return
        if name in self.functions and self.own:
            self._follow(f".{name}", self.functions[name], node, values, own=True)
            return
        given = [*node.args, *(k.value for k in node.keywords if k.arg is not None)]
        if not any(self._is_namespace(a) for a in given):
            return
        path = self._path(func)
        if path is None:  # a builtin, or a method of an object: neither is known to bind anything
            return
        found = self.function(path)
        if isinstance(found, Outside):
            self.generated |= not found.reads_only
        elif found is not None:
            self._follow(path, found, node, values, own=False)

    def _set(self, target: ast.expr, names: frozenset[str] | None) -> None:
        if self._is_self(target):
            self.binds |= names is None
        elif (path := self._path(target)) is not None:
            before = self.sets.get(path, frozenset())
            self.sets[path] = None if names is None or before is None else before | names

    def _follow(self, key: str, func: ast.FunctionDef, call: ast.Call, values: Values, own: bool) -> None:
        """What `func`'s own body binds in the module, called as `call`: with the module's namespace as an argument,
        and through its own `globals()` when the module itself defines it."""
        if self.depth >= MAX_CALL_DEPTH or key in self.active:
            return
        params = [a.arg for a in (*func.args.posonlyargs, *func.args.args)]
        given = dict(zip(params, call.args, strict=False))
        given |= {k.arg: k.value for k in call.keywords if k.arg is not None}
        if own and not self.depth:
            self._offer(func, given)
        inside: dict[str, frozenset[str] | None] = {
            p: self._key(v, values) if isinstance(v, (ast.Constant, ast.Name)) else None
            for p, v in given.items()
        }
        saved = self.namespaces, self.selves, self.lists, self.bound, self.own
        every = {a.arg for a in (*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs)}
        passed = {p for p, v in given.items() if self._is_namespace(v)}
        self.namespaces = (self.namespaces - every if own else set()) | passed
        self.selves = self.selves - every if own else set()
        self.lists = {k: v for k, v in self.lists.items() if k not in every} if own else {}
        self.bound = {k: v for k, v in self.bound.items() if k not in every} if own else {}
        self.own = own
        self.depth += 1
        self.active.add(key)
        try:
            for st in func.body:
                self.visit(st, inside)
        finally:
            self.namespaces, self.selves, self.lists, self.bound, self.own = saved
            self.depth -= 1
            self.active.discard(key)

    def _offer(self, func: ast.FunctionDef, given: Mapping[str, ast.expr]) -> None:
        """The names `func` appends to `__all__` only under an `if`, as the call gives them."""
        for test in (n for st in func.body for n in _run_nodes(st) if isinstance(n, ast.If)):
            for node in (n for st in test.body for n in _run_nodes(st)):
                if (
                    isinstance(node, ast.Call)
                    and ast.unparse(node.func) == "__all__.append"
                    and len(node.args) == 1
                    and isinstance(node.args[0], ast.Name)
                    and isinstance(name := given.get(node.args[0].id), ast.Constant)
                    and isinstance(name.value, str)
                ):
                    self.optional.add(name.value)


def _run_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """`node` and what is inside it, except the bodies of functions and classes."""
    if isinstance(node, _NOT_RUN):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _run_nodes(child)
