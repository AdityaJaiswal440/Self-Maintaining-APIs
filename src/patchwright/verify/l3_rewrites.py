"""Check that every `r["x"]` the patch turned into `r.x` really is on an SDK response (Section 6.5).

The patch engine recognises response variables by name for a whole file, so a plain dict with the
same name in another function is rewritten too, and then breaks at runtime. Each rewrite has to be
proven here: in its own scope, the variable can only hold the result of a completion call, or None
until a planned call has set it.
"""

from __future__ import annotations

import ast
import builtins

from patchwright.patch.tier_a_libcst.response_access import _RESPONSE_ATTR_KEYS as RESPONSE_KEYS
from patchwright.verify.l3_arguments import set_only_in_its_scope, value_at
from patchwright.verify.l3_scopes import Binding, FileScopes, FunctionNode, Scope

_RESPONSE_CALL = ".chat.completions.create"
_LINKS = RESPONSE_KEYS | {"function"}
# What reading `None["x"]` or `None.x` raises. The patch swaps one error for another.
_READ_ERRORS = (TypeError, KeyError, AttributeError)
_OWNERS = (FunctionNode, ast.Lambda, ast.ClassDef)


def unproven_rewrites(
    original: FileScopes, patched: FileScopes, planned: set[tuple[int, int]]
) -> list[ast.Attribute]:
    """Attributes in `patched` that were dict accesses in `original` and are not proven right.

    `planned` holds the (line, column) of the patched calls that L3 checks as planned sites.
    """
    before, after = _accesses(original), _accesses(patched)
    same_layout = _layout(original) == _layout(patched)
    unproven = []
    for place, nodes in after.items():
        old = before.get(place, [])
        if same_layout and len(old) == len(nodes):
            pairs = zip(old, nodes, strict=True)
            rewritten = [new for was, new in pairs if isinstance(was, ast.Subscript)]
        else:  # cannot tell which ones changed
            rewritten = nodes
        unproven += [
            node
            for node in rewritten
            if isinstance(node, ast.Attribute) and not _is_on_response(patched, node, planned)
        ]
    return sorted(unproven, key=lambda node: (node.lineno, node.col_offset))


def _owners(scopes: FileScopes) -> dict[ast.AST, int]:
    nodes = (n for n in ast.walk(scopes.tree) if isinstance(n, _OWNERS))
    return {node: number for number, node in enumerate(nodes, start=1)}


def _layout(scopes: FileScopes) -> list[tuple[str, str]]:
    return [(type(node).__name__, getattr(node, "name", "")) for node in _owners(scopes)]


def _accesses(scopes: FileScopes) -> dict[tuple[int, str, str], list[ast.expr]]:
    """`r["x"]` and `r.x` per (enclosing function, `r`, `x`), in reading order."""
    owners = _owners(scopes)
    found: dict[tuple[int, str, str], list[ast.expr]] = {}
    for node in ast.walk(scopes.tree):
        if isinstance(node, ast.Attribute):
            key: object = node.attr
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            key = node.slice.value
        else:
            continue
        root = _root(node)
        if not isinstance(key, str) or key not in RESPONSE_KEYS or root is None:
            continue
        owner = scopes.parents.get(node)
        while owner is not None and owner not in owners:
            owner = scopes.parents.get(owner)
        found.setdefault((owners.get(owner, 0), root.id, key), []).append(node)
    for nodes in found.values():
        nodes.sort(key=lambda n: (n.lineno, n.col_offset, n.end_lineno, n.end_col_offset))
    return found


def _root(node: ast.expr) -> ast.Name | None:
    while isinstance(node, ast.Subscript | ast.Attribute):
        node = node.value
    return node if isinstance(node, ast.Name) else None


def _is_on_response(
    scopes: FileScopes, access: ast.Attribute, planned: set[tuple[int, int]]
) -> bool:
    link: ast.expr = access.value
    while isinstance(link, ast.Subscript | ast.Attribute):
        if isinstance(link, ast.Attribute) and link.attr not in _LINKS:
            return False
        if isinstance(link, ast.Subscript) and not _is_list_item(link):
            return False  # what is behind `r["metadata"]` is a plain dict
        link = link.value
    if not isinstance(link, ast.Name) or (found := scopes.bindings_of(link)) is None:
        return False
    source = value_at(scopes, link)
    candidates = found[1] if source is None else [source]
    if all(_is_response(scopes, binding) for binding in candidates):
        return True
    return _is_none_or_planned(scopes, link, *found, planned) and not _error_is_caught(
        scopes, access
    )


def _is_none_or_planned(
    scopes: FileScopes,
    use: ast.Name,
    home: Scope,
    bindings: list[Binding],
    planned: set[tuple[int, int]],
) -> bool:
    """Every assignment, all in the function that reads it, is None or a planned response.

    If it is still None, the old code failed at this place as well.
    """
    scope: Scope | None = scopes.scope_of[use]
    while scope is not None and scope.kind == "comprehension":
        scope = scope.parent
    if scope is not home or not set_only_in_its_scope(scopes, home, bindings):
        return False
    calls = [b for b in bindings if not _is_none_value(b)]
    return bool(calls) and all(
        _is_response(scopes, b) and _call_position(b) in planned for b in calls
    )


def _is_none_value(binding: Binding) -> bool:
    is_none = isinstance(binding.value, ast.Constant) and binding.value.value is None
    return binding.kind == "value" and is_none


def _call_position(binding: Binding) -> tuple[int, int]:
    value = binding.value.value if isinstance(binding.value, ast.Await) else binding.value
    return value.lineno, value.col_offset  # type: ignore[union-attr]


def _error_is_caught(scopes: FileScopes, access: ast.Attribute) -> bool:
    """Inside a `try` (or `suppress`) that may react to the error of reading from None."""
    node: ast.AST = access
    while (parent := scopes.parents.get(node)) is not None:
        if isinstance(parent, FunctionNode | ast.Lambda):
            return False
        if isinstance(parent, ast.Try | ast.TryStar) and node in parent.body:
            if any(_may_catch(scopes, handler.type) for handler in parent.handlers):
                return True
        elif isinstance(parent, ast.With | ast.AsyncWith) and node in parent.body:
            for item in parent.items:
                if "suppress" in ast.unparse(item.context_expr):
                    return True
        node = parent
    return False


def _may_catch(scopes: FileScopes, caught: ast.expr | None) -> bool:
    if caught is None:
        return True
    if isinstance(caught, ast.Tuple):
        return any(_may_catch(scopes, item) for item in caught.elts)
    if isinstance(caught, ast.Name) and scopes.bindings_of(caught) is None:
        known = getattr(builtins, caught.id, None)
        if isinstance(known, type):
            return any(issubclass(error, known) for error in _READ_ERRORS)
    resolved = scopes.resolve(caught)
    return resolved is None or resolved.dotted.split(".")[0] != "openai"


def _is_list_item(node: ast.Subscript) -> bool:
    """`r.choices[0]` or `r.choices[i]`."""
    return isinstance(node.value, ast.Attribute) and node.value.attr in {"choices", "tool_calls"}


def _is_response(scopes: FileScopes, binding: Binding) -> bool:
    value = binding.value
    if isinstance(value, ast.Await):
        value = value.value
    if binding.kind != "value" or not isinstance(value, ast.Call):
        return False
    if isinstance(binding.node, ast.With | ast.AsyncWith):
        return False
    called = scopes.resolve(value.func)
    return (
        called is not None
        and called.is_instance
        and called.dotted.startswith("openai.")
        and called.dotted.endswith(_RESPONSE_CALL)
    )
