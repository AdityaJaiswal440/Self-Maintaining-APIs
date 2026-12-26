"""What a dict passed to an SDK call contains, when that can be known (Section 6.5, L3).

`create(**extras)`, `create(params=body)` and `create(body)` are only checkable if every key of the
dict is known at the call. Anything that may add or change keys unseen makes the dict unknown.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from patchwright.verify.l3.scopes import Binding, FileScopes, FunctionNode, Scope, preceding

_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_READING_METHODS = frozenset({"get", "items", "keys", "values", "copy"})
_READING_CALLS = frozenset({"print", "len", "str", "repr", "sorted", "list", "dict", "bool"})
_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "dumps"})
_SDK_ROOTS = ("openai.", "stripe.")


@dataclass
class DictContents:
    """Known items; `maybe` are keys only set on some paths; `complete` means nothing is missing."""

    items: dict[str, ast.expr] = field(default_factory=dict)
    maybe: set[str] = field(default_factory=set)
    complete: bool = True

    def add(self, key: str, value: ast.expr, *, certain: bool) -> None:
        if certain:
            self.maybe.discard(key)
        elif key in self.items:
            self.complete = False  # one of two values; which one is unknown
        else:
            self.maybe.add(key)
        self.items[key] = value

    def merge(self, other: DictContents, *, certain: bool = True) -> None:
        for key, value in other.items.items():
            self.add(key, value, certain=certain and key not in other.maybe)
        self.complete = self.complete and other.complete


UNKNOWN = DictContents(complete=False)


def dict_contents(scopes: FileScopes, node: ast.expr, depth: int = 0) -> DictContents:
    """The contents of a dict expression at the place where it is used."""
    if depth > 4:
        return UNKNOWN
    if isinstance(node, ast.Dict):
        out = DictContents()
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                out.merge(dict_contents(scopes, value, depth + 1))
            elif isinstance(key, ast.Constant) and isinstance(key.value, str):
                out.add(key.value, value, certain=True)
            else:
                out.complete = False
        return out
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        if scopes.bindings_of(node.func) is not None:
            return UNKNOWN
        return _keyword_contents(scopes, node, depth)
    if isinstance(node, ast.Name):
        return _name_contents(scopes, node, depth)
    return UNKNOWN


def _keyword_contents(scopes: FileScopes, call: ast.Call, depth: int) -> DictContents:
    """`dict(base, a=1, **more)` and the arguments of `d.update(...)`."""
    out = DictContents()
    if len(call.args) > 1:
        return UNKNOWN
    for arg in call.args:
        out.merge(dict_contents(scopes, arg, depth + 1))
    for keyword in call.keywords:
        if keyword.arg is None:
            out.merge(dict_contents(scopes, keyword.value, depth + 1))
        else:
            out.add(keyword.arg, keyword.value, certain=True)
    return out


def value_at(scopes: FileScopes, use: ast.Name) -> Binding | None:
    """The one assignment a name certainly has its value from where it is used."""
    found = scopes.bindings_of(use)
    if found is None:
        return None
    if not set_only_in_its_scope(scopes, *found):
        return None
    always, deferred, in_loop = _path(scopes, use, found[0])
    return _source(found[1], always, use, deferred=deferred, in_loop=in_loop)


def set_only_in_its_scope(scopes: FileScopes, home: Scope, bindings: list[Binding]) -> bool:
    """False if another function changes the name with `global` or `nonlocal`."""
    return all(
        isinstance(binding.node, ast.arg) or scopes.scope_of.get(binding.node) is home
        for binding in bindings
    )


def _name_contents(scopes: FileScopes, use: ast.Name, depth: int) -> DictContents:
    found = scopes.bindings_of(use)
    if found is None:
        return UNKNOWN
    home, bindings = found
    if not set_only_in_its_scope(scopes, home, bindings):
        return UNKNOWN
    always, deferred, in_loop = _path(scopes, use, home)
    source = _source(bindings, always, use, deferred=deferred, in_loop=in_loop)
    if source is None or source.value is None:
        return UNKNOWN
    out = DictContents()
    out.merge(dict_contents(scopes, source.value, depth + 1))

    names = [n for n in ast.walk(scopes.tree) if isinstance(n, ast.Name) and n.id == use.id]
    for name in sorted(names, key=_position):
        same = scopes.bindings_of(name) if name in scopes.scope_of else None
        if name is use or same is None or same[0] is not home or not isinstance(name.ctx, ast.Load):
            continue
        same_function = scopes.scope_of[name] is scopes.scope_of[use]
        if same_function and not deferred:
            is_later = _position(name) > _position(use)
            is_replaced = source.node in always and _position(name) < _position(source.node)
            if is_replaced or (is_later and not in_loop):
                continue
        change = _change(scopes, name, depth)
        if change is None:
            return UNKNOWN
        stmt, contents = change
        out.merge(contents, certain=stmt in always)
    return out


def _path(scopes: FileScopes, use: ast.Name, home: Scope) -> tuple[set[ast.AST], bool, bool]:
    """Statements that always run before `use`; is `use` in a nested function; is it in a loop."""
    always: set[ast.AST] = set()
    deferred = in_loop = False
    node: ast.AST = use
    while node is not home.node:
        parent = scopes.parents[node]
        always.update(preceding(parent, node))
        in_loop = in_loop or isinstance(parent, _LOOPS)
        if parent is home.node:
            break
        deferred = deferred or isinstance(parent, FunctionNode | ast.Lambda)
        node = parent
    if deferred:  # called at an unknown time, normally after the enclosing body has run
        always.update(getattr(home.node, "body", []))
    return always, deferred, in_loop


def _source(
    bindings: list[Binding], always: set[ast.AST], use: ast.Name, *, deferred: bool, in_loop: bool
) -> Binding | None:
    """The one assignment the name has its value from at `use`."""
    if len(bindings) == 1:
        return bindings[0] if bindings[0].kind == "value" else None
    if deferred:
        return None
    before = [b for b in bindings if b.node in always and b.kind == "value"]
    if not before:
        return None
    latest = max(before, key=lambda b: _position(b.node))
    for other in bindings:
        place = _position(other.node)
        replaced = place < _position(latest.node)
        if other is not latest and not replaced and (in_loop or place <= _position(use)):
            return None
    return latest


def _position(node: ast.AST) -> tuple[int, int]:
    return node.lineno, node.col_offset  # type: ignore[attr-defined]


def _change(
    scopes: FileScopes, name: ast.Name, depth: int
) -> tuple[ast.AST | None, DictContents] | None:
    """What one other use of the dict adds to it; None if it may change it in an unknown way."""
    parent = scopes.parents[name]
    outer = scopes.parents.get(parent)
    nothing = (None, DictContents())
    if isinstance(parent, ast.Subscript) and parent.value is name:
        if isinstance(parent.ctx, ast.Load):
            is_changed = isinstance(outer, ast.Attribute) or (
                isinstance(outer, ast.Subscript) and not isinstance(outer.ctx, ast.Load)
            )
            return None if is_changed else nothing
        key = parent.slice
        if (
            isinstance(outer, ast.Assign)
            and len(outer.targets) == 1
            and isinstance(key, ast.Constant)
            and isinstance(key.value, str)
        ):
            return outer, DictContents(items={key.value: outer.value})
        return None
    if isinstance(parent, ast.Attribute):
        if parent.attr in _READING_METHODS:
            return nothing
        if parent.attr == "update" and isinstance(outer, ast.Call) and outer.func is parent:
            return scopes.parents.get(outer), _keyword_contents(scopes, outer, depth + 1)
        return None
    if isinstance(parent, ast.keyword) and parent.arg is not None:
        parent = outer
    if isinstance(parent, ast.Call) and parent.func is not name:
        return nothing if _only_reads(scopes, parent.func) else None
    if isinstance(parent, ast.Dict):
        index = next((i for i, value in enumerate(parent.values) if value is name), None)
        return nothing if index is not None and parent.keys[index] is None else None
    is_read = isinstance(parent, ast.keyword | ast.Compare | ast.FormattedValue | ast.If | ast.For)
    return nothing if is_read else None


def _only_reads(scopes: FileScopes, func: ast.expr) -> bool:
    """`print(d)`, `log.info(d)`, `json.dumps(d)` and SDK calls do not add keys."""
    if isinstance(func, ast.Name) and func.id in _READING_CALLS:
        return scopes.bindings_of(func) is None
    if isinstance(func, ast.Attribute) and func.attr in _LOG_METHODS:
        return True
    resolved = scopes.resolve(func)
    return resolved is not None and resolved.dotted.startswith(_SDK_ROOTS)
