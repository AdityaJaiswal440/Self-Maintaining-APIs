"""Follow the response of a migrated call and find old dict-style access still used on it.

In openai-python v0 a response was a dict (`r["choices"]`); in v1 it is an object and the same
code raises. The tracker follows a response through variables, attributes, containers, function
arguments and return values across the repo's non-test files.

If a response goes somewhere that cannot be followed, the call is only blocked when the repo still
contains old-style access that it might reach. A repo with no such access left is never blocked.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, field

from patchwright.patch.tier_a_libcst.response_access import _RESPONSE_ATTR_KEYS as RESPONSE_KEYS
from patchwright.verify.l3.scopes import FileScopes, FunctionNode, Scope, preceding

OBJECT, GROUP = "object", "group"  # a response (or part of one) / a container holding some
NOTHING: frozenset[str] = frozenset()
_ONE, _MANY = frozenset({OBJECT}), frozenset({GROUP})

_PLAIN_FIELDS = RESPONSE_KEYS - {
    "choices", "usage", "message", "delta", "function_call", "tool_calls",
}  # fmt: skip
_LIST_FIELDS = frozenset({"choices", "tool_calls"})
_DICT_METHODS = frozenset({
    "get", "items", "keys", "values", "pop", "popitem", "setdefault", "update", "to_dict_recursive",
})  # fmt: skip
_TO_PLAIN = frozenset({"model_dump", "model_dump_json", "to_dict", "to_json", "dict", "json"})
_ADDERS = frozenset({
    "append", "appendleft", "add", "insert", "extend", "put", "put_nowait", "setdefault", "update",
})  # fmt: skip
_LOGGING = frozenset({
    "debug", "info", "warning", "error", "exception", "critical", "log", "write",
})  # fmt: skip
_SAFE_BUILTINS = frozenset({
    "print", "str", "repr", "len", "bool", "type", "id", "isinstance", "hasattr", "format",
    "callable",
})  # fmt: skip
_GROUPING_BUILTINS = frozenset({
    "list", "tuple", "set", "sorted", "enumerate", "zip", "reversed", "iter",
})  # fmt: skip
_NEEDS_DICT = frozenset({
    "dict", "json.dumps", "json.dump", "flask.jsonify", "jsonify",
    "fastapi.responses.JSONResponse", "starlette.responses.JSONResponse", "django.http.JsonResponse",
})  # fmt: skip
_SAME_VALUE = frozenset({"copy.copy", "copy.deepcopy", "typing.cast"})


@dataclass
class ResponseUse:
    """What happens to the response of one call."""

    old_access: list[str] = field(default_factory=list)  # "file:line: code"
    lost_track: list[str] = field(default_factory=list)


class ResponseTracker:
    def __init__(self, files: dict[str, FileScopes], sdk: str) -> None:
        self.files = files
        self.sdk = sdk
        self.functions: dict[str, list[tuple[str, FunctionNode]]] = defaultdict(list)
        self.classes: dict[str, list[tuple[str, ast.ClassDef]]] = defaultdict(list)
        for rel, scopes in files.items():
            for node in ast.walk(scopes.tree):
                if isinstance(node, FunctionNode):
                    self.functions[node.name].append((rel, node))
                elif isinstance(node, ast.ClassDef):
                    self.classes[node.name].append((rel, node))
        self.possible_old_access = [
            place for rel, scopes in files.items() for place in _old_looking_access(rel, scopes)
        ]

    def follow(self, sources: list[ast.Call]) -> ResponseUse:
        """Everything that happens to the responses returned by these calls."""
        return _Run(self, set(sources)).result()

    def problems(self, sources: list[ast.Call]) -> list[str]:
        """Reasons why old-style access may still be used on the response; empty if it cannot."""
        use = self.follow(sources)
        if use.old_access:
            return [f"Old-style access left on the response at {p}" for p in use.old_access]
        if use.lost_track and self.possible_old_access:
            reach = self.possible_old_access[0]
            lost = f"Response cannot be followed past {use.lost_track[0]}"
            return [f"{lost}; old-style access that it may reach is still at {reach}"]
        return []


class _Run:
    """One fixpoint computation. Knowledge only grows, so repeating until stable terminates."""

    def __init__(self, tracker: ResponseTracker, sources: set[ast.Call]) -> None:
        self.t = tracker
        self.sources = sources
        self.names: dict[tuple[Scope, str], dict[ast.AST, frozenset[str]]] = defaultdict(dict)
        self.module_names: dict[str, frozenset[str]] = defaultdict(frozenset)
        self.attributes: dict[str, frozenset[str]] = defaultdict(frozenset)
        self.returns: dict[ast.AST, frozenset[str]] = defaultdict(frozenset)
        self.old_access: dict[str, None] = {}
        self.lost_track: dict[str, None] = {}
        self.changed = False
        self.rel = ""
        self.scopes: FileScopes = next(iter(tracker.files.values()))

    def result(self) -> ResponseUse:
        while True:
            self.changed = False
            for rel, scopes in self.t.files.items():
                self.rel, self.scopes = rel, scopes
                for node in ast.walk(scopes.tree):
                    self._visit(node)
            if not self.changed:
                return ResponseUse(list(self.old_access), list(self.lost_track))

    # ---------- recording ----------
    def _place(self, node: ast.AST) -> str:
        code = " ".join(ast.unparse(node).split())
        return f"{self.rel}:{getattr(node, 'lineno', 0)}: `{code[:80]}`"

    def _old(self, node: ast.AST) -> None:
        self.old_access.setdefault(self._place(node))

    def _lost(self, node: ast.AST) -> None:
        self.lost_track.setdefault(self._place(node))

    def _grow(self, table: dict, key: object, kinds: frozenset[str]) -> None:
        old = table.get(key, NOTHING)
        if not kinds <= old:
            table[key] = old | kinds
            self.changed = True

    def _bind(self, target: ast.expr, kinds: frozenset[str], stmt: ast.AST) -> None:
        if not kinds:
            return
        if isinstance(target, ast.Name):
            home = self.scopes._home(target.id, self.scopes.scope_of[target])
            if home is not None:
                self._grow(self.names[home, target.id], stmt, kinds)
                if home is self.scopes.module:
                    self._grow(self.module_names, target.id, kinds)
        elif isinstance(target, ast.Attribute):
            self._grow(self.attributes, target.attr, kinds)
        elif isinstance(target, ast.Subscript | ast.Starred):
            self._bind(target.value, _MANY, stmt)
        elif isinstance(target, ast.Tuple | ast.List):
            for element in target.elts:
                self._bind(element, _element(kinds), stmt)

    # ---------- statements ----------
    def _visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                self._assign(target, node.value, node)
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr | ast.AugAssign) and node.value:
            self._bind(node.target, self.kinds(node.value), node)
        elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
            self._bind(node.target, _element(self.kinds(node.iter)), node)
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    kinds = self.kinds(item.context_expr)
                    self._bind(item.optional_vars, kinds | _element(kinds), node)
        elif isinstance(node, ast.Return | ast.Yield | ast.YieldFrom) and node.value:
            self._return(node)
        elif isinstance(node, ast.Lambda):
            if self.kinds(node.body):
                self._lost(node)
        elif isinstance(node, ast.Match):
            patterns = (p for case in node.cases for p in ast.walk(case.pattern))
            if OBJECT in self.kinds(node.subject) and any(
                isinstance(p, ast.MatchMapping) for p in patterns
            ):
                self._old(node.subject)
        elif isinstance(node, ast.Compare):
            for op, right in zip(node.ops, node.comparators, strict=True):
                if isinstance(op, ast.In | ast.NotIn) and OBJECT in self.kinds(right):
                    self._old(node)
        elif isinstance(node, ast.Subscript):
            if OBJECT in self.kinds(node.value) and not _is_position(node.slice):
                self._old(node)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None and OBJECT in self.kinds(value):
                    self._old(node)
        elif isinstance(node, ast.Call):
            self._call(node)
        if isinstance(node, ast.Name | ast.Attribute) and isinstance(node.ctx, ast.Load):
            self._function_reference(node)

    def _assign(self, target: ast.expr, value: ast.expr, stmt: ast.AST) -> None:
        if (
            isinstance(target, ast.Tuple | ast.List)
            and isinstance(value, ast.Tuple | ast.List)
            and len(target.elts) == len(value.elts)
        ):
            for sub_target, sub_value in zip(target.elts, value.elts, strict=True):
                self._assign(sub_target, sub_value, stmt)
        else:
            self._bind(target, self.kinds(value), stmt)

    def _return(self, node: ast.Return | ast.Yield | ast.YieldFrom) -> None:
        kinds = self.kinds(node.value)
        if not kinds:
            return
        function: ast.AST = node
        while not isinstance(function, FunctionNode | ast.Lambda | ast.Module):
            function = self.scopes.parents[function]
        if not isinstance(node, ast.Return):
            kinds = _MANY
        self._grow(self.returns, function, kinds)
        if isinstance(function, FunctionNode) and any(
            "property" in ast.unparse(d) for d in function.decorator_list
        ):
            self._grow(self.attributes, function.name, kinds)

    def _function_reference(self, node: ast.Name | ast.Attribute) -> None:
        """A function that returns a response is handed around instead of being called."""
        parent = self.scopes.parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            return
        name = node.id if isinstance(node, ast.Name) else node.attr
        returns_response = any(self.returns.get(f) for _, f in self.t.functions.get(name, []))
        if returns_response and (isinstance(node, ast.Attribute) or self._functions_for(node)):
            self._lost(node)

    # ---------- calls ----------
    def _functions_for(self, func: ast.expr) -> list[tuple[str, FunctionNode]]:
        """Repo functions a call may run. Methods are matched by name, on purpose too widely."""
        if isinstance(func, ast.Attribute):
            return self.t.functions.get(func.attr, []) + self._constructors(func.attr)
        if not isinstance(func, ast.Name) or (found := self.scopes.bindings_of(func)) is None:
            return []
        result = []
        for binding in found[1]:
            if isinstance(binding.node, FunctionNode):
                result.append((self.rel, binding.node))
            elif isinstance(binding.node, ast.ClassDef):
                result += self._constructors(func.id)
            elif binding.kind == "import":
                name = binding.dotted.rsplit(".", 1)[-1]
                result += self.t.functions.get(name, []) + self._constructors(name)
        return result

    def _constructors(self, name: str) -> list[tuple[str, FunctionNode]]:
        return [
            (rel, stmt)
            for rel, cls in self.t.classes.get(name, [])
            for stmt in cls.body
            if isinstance(stmt, FunctionNode) and stmt.name == "__init__"
        ]

    def _call(self, node: ast.Call) -> None:
        name = self._callee_name(node.func)
        given: list[tuple[int | str | None, ast.expr, frozenset[str]]] = []
        for index, arg in enumerate(node.args):
            given.append((index, arg, self.kinds(arg)))
        for keyword in node.keywords:
            kinds = self.kinds(keyword.value)
            if keyword.arg is None and OBJECT in kinds:
                self._old(node)  # f(**response)
            given.append((keyword.arg, keyword.value, kinds))
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in _DICT_METHODS
            and OBJECT in self.kinds(node.func.value)
        ):
            self._old(node)
        given = [entry for entry in given if entry[2]]
        if not given:
            return
        if name in _NEEDS_DICT:
            self._old(node)
            return
        if name in _SAFE_BUILTINS | _GROUPING_BUILTINS | _SAME_VALUE | {
            "getattr",
            "next",
            "max",
            "min",
        }:
            return
        functions = self._functions_for(node.func)
        for rel, function in functions:
            self._pass_arguments(node, rel, function, given)
        if functions or name.split(".")[0] == self.t.sdk:
            return
        if isinstance(node.func, ast.Attribute):
            if node.func.attr in _ADDERS:
                self._bind(node.func.value, _MANY, node)
                return
            if node.func.attr in _LOGGING:
                return
        self._lost(node)

    def _callee_name(self, func: ast.expr) -> str:
        """`json.dumps`, or the bare name of a builtin that nothing in the file redefines."""
        resolved = self.scopes.resolve(func)
        if resolved is not None:
            return resolved.dotted
        if isinstance(func, ast.Name) and self.scopes.bindings_of(func) is None:
            return func.id
        return ""

    def _pass_arguments(
        self,
        call: ast.Call,
        rel: str,
        function: FunctionNode,
        given: list[tuple[int | str | None, ast.expr, frozenset[str]]],
    ) -> None:
        scopes = self.t.files[rel]
        args = function.args
        positional = [*args.posonlyargs, *args.args]
        in_class = isinstance(scopes.parents[function], ast.ClassDef)
        static = any("staticmethod" in ast.unparse(d) for d in function.decorator_list)
        skip_self = 1 if in_class and not static else 0
        scope = scopes.scope_of[function.body[0]]
        by_name = {arg.arg: arg for arg in [*positional, *args.kwonlyargs]}
        for key, value, kinds in given:
            if isinstance(value, ast.Starred) or key is None:  # f(*responses)
                targets, kinds = list(by_name.values())[skip_self:], _element(kinds)
            elif isinstance(key, int):
                targets = positional[skip_self + key : skip_self + key + 1] or [args.vararg]
            else:
                targets = [by_name.get(key, args.kwarg)]
            for arg in filter(None, targets):
                is_group = arg is args.vararg or arg is args.kwarg
                self._grow(self.names[scope, arg.arg], arg, _MANY if is_group else kinds)

    # ---------- expressions ----------
    def kinds(self, node: ast.expr | None) -> frozenset[str]:
        """Whether an expression may be (part of) a response, or a container of some."""
        if isinstance(node, ast.Name):
            return self._name_kinds(node)
        if isinstance(node, ast.Attribute):
            return self._field(self.kinds(node.value), node.attr) | self.attributes[node.attr]
        if isinstance(node, ast.Subscript):
            value = self.kinds(node.value)
            if GROUP in value:
                return _ONE
            return value if _is_position(node.slice) else NOTHING
        if isinstance(node, ast.Call):
            return self._call_kinds(node)
        if isinstance(node, ast.Await | ast.Starred | ast.NamedExpr):
            return self.kinds(node.value)
        if isinstance(node, ast.IfExp):
            return self.kinds(node.body) | self.kinds(node.orelse)
        if isinstance(node, ast.BoolOp):
            return frozenset().union(*(self.kinds(value) for value in node.values))
        if isinstance(node, ast.BinOp):
            return (self.kinds(node.left) | self.kinds(node.right)) & _MANY
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            return _MANY if any(self.kinds(e) for e in node.elts) else NOTHING
        if isinstance(node, ast.Dict):
            return _MANY if any(self.kinds(v) for v in node.values) else NOTHING
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
            return _MANY if self.kinds(node.elt) else NOTHING
        if isinstance(node, ast.DictComp):
            return _MANY if self.kinds(node.value) else NOTHING
        return NOTHING

    def _name_kinds(self, node: ast.Name) -> frozenset[str]:
        found = self.scopes.bindings_of(node)
        if found is None:
            return NOTHING
        home, bindings = found
        known = NOTHING
        for binding in bindings:
            if binding.kind == "import":
                known |= self.module_names[binding.dotted.rsplit(".", 1)[-1]]
        stored = self.names.get((home, node.id), {})
        if not stored:
            return known
        latest = _latest_assignment(self.scopes, node, home)
        for stmt, kinds in stored.items():
            if latest is None or stmt is latest or _between(latest, stmt, node):
                known |= kinds
        return known

    def _field(self, value: frozenset[str], name: str) -> frozenset[str]:
        if OBJECT not in value or name in _PLAIN_FIELDS:
            return NOTHING
        return _MANY if name in _LIST_FIELDS else _ONE

    def _call_kinds(self, node: ast.Call) -> frozenset[str]:
        if node in self.sources:
            return _ONE
        result = NOTHING
        for _, function in self._functions_for(node.func):
            result |= self.returns[function]
        name = self._callee_name(node.func)
        arguments = frozenset().union(*(self.kinds(arg) for arg in node.args))
        if name in _GROUPING_BUILTINS and arguments:
            result |= _MANY
        elif name in _SAME_VALUE:
            result |= arguments
        elif name in {"next", "max", "min"}:
            result |= _element(arguments)
        elif name == "getattr" and len(node.args) >= 2:
            field_name = node.args[1]
            if isinstance(field_name, ast.Constant):
                result |= self._field(self.kinds(node.args[0]), str(field_name.value))
        if isinstance(node.func, ast.Attribute):
            receiver = self.kinds(node.func.value)
            method = node.func.attr
            if OBJECT in receiver and method not in _TO_PLAIN | _DICT_METHODS:
                result |= _ONE
            if GROUP in receiver:
                result |= _MANY if method in {"items", "values", "copy"} else _ONE
        return result


def _element(kinds: frozenset[str]) -> frozenset[str]:
    """What iterating over a value yields. A streamed response yields response chunks."""
    return _ONE if kinds else NOTHING


def _is_position(index: ast.expr) -> bool:
    """`x[0]`, `x[-1]`, `x[1:]`: list-style access, which no v0 response dict ever supported."""
    if isinstance(index, ast.UnaryOp):
        index = index.operand
    return isinstance(index, ast.Slice) or (
        isinstance(index, ast.Constant) and isinstance(index.value, int)
    )


def _latest_assignment(scopes: FileScopes, use: ast.Name, home: Scope) -> ast.stmt | None:
    """The plain assignment that always runs last before `use`, making earlier ones irrelevant."""
    node: ast.AST = use
    while node is not home.node:
        parent = scopes.parents[node]
        if isinstance(node, FunctionNode | ast.Lambda):
            return None  # runs later, at an unknown time
        for stmt in preceding(parent, node):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else []
            if any(isinstance(t, ast.Name) and t.id == use.id for t in targets):
                return stmt
        node = parent
    return None


def _between(first: ast.AST, stmt: ast.AST, use: ast.Name) -> bool:
    return first.end_lineno <= stmt.lineno <= use.lineno and stmt is not first  # type: ignore[attr-defined]


def _old_looking_access(rel: str, scopes: FileScopes) -> list[str]:
    """Places that read a response key from something not known to be a plain dict."""
    places = []
    for node in ast.walk(scopes.tree):
        key: ast.expr | None = None
        base: ast.expr | None = None
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            key, base = node.slice, node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "get" and node.args:
                key, base = node.args[0], node.func.value
            elif node.func.attr == "to_dict_recursive":
                places.append(f"{rel}:{node.lineno}: `{ast.unparse(node)[:80]}`")
        if not isinstance(key, ast.Constant) or key.value not in RESPONSE_KEYS or base is None:
            continue
        if isinstance(node, ast.expr) and not _is_plain_dict(base, scopes):
            places.append(f"{rel}:{node.lineno}: `{ast.unparse(node)[:80]}`")
    return places


def _is_plain_dict(node: ast.expr, scopes: FileScopes, depth: int = 0) -> bool:
    """A dict literal, parsed JSON, or a part of one."""
    while isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Dict | ast.DictComp):
        return True
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in _TO_PLAIN:
            return True
        resolved = scopes.resolve(node.func)
        return resolved is not None and resolved.dotted in {"json.loads", "json.load"}
    if isinstance(node, ast.Attribute):
        resolved = scopes.resolve(node)
        return resolved is not None and resolved.dotted == "os.environ"
    if isinstance(node, ast.Name) and depth < 5 and (found := scopes.bindings_of(node)):
        return all(
            binding.value is not None and _is_plain_dict(binding.value, scopes, depth + 1)
            for binding in found[1]
        )
    return False
