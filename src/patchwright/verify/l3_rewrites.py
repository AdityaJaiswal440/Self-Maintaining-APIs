"""Check that every `r["x"]` the patch turned into `r.x` really is on an SDK response (Section 6.5).

The patch engine recognises response variables by name for a whole file, so a plain dict with the
same name in another function is rewritten too, and then breaks at runtime. Each rewrite has to be
proven here: in its own scope, the variable can only hold the result of a completion call.
"""

from __future__ import annotations

import ast

from patchwright.patch.tier_a_libcst.response_access import _RESPONSE_ATTR_KEYS as RESPONSE_KEYS
from patchwright.verify.l3_arguments import value_at
from patchwright.verify.l3_scopes import Binding, FileScopes, FunctionNode

_RESPONSE_CALL = ".chat.completions.create"
_LINKS = RESPONSE_KEYS | {"function"}
_OWNERS = (FunctionNode, ast.Lambda, ast.ClassDef)


def unproven_rewrites(original: FileScopes, patched: FileScopes) -> list[ast.Attribute]:
    """Attributes in `patched` that were dict accesses in `original` and are not proven right."""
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
            if isinstance(node, ast.Attribute) and not _is_on_response(patched, node)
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


def _is_on_response(scopes: FileScopes, access: ast.Attribute) -> bool:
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
    return all(_is_response(scopes, binding) for binding in candidates)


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
