"""The patch must not create a new way for a module-level client to be missing (Section 6.5, L3).

A client created only in the `__main__` block, in one branch or behind a `global` does not exist
until that code has run. That is acceptable if the file worked like this before the patch. It is
not if the patch put the client there (by replacing `openai.api_key = ...`), or if it made an old
call depend on such a client.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator

from patchwright.verify.l3_scopes import (
    Binding,
    FileScopes,
    FunctionNode,
    always_binds,
    owner_numbers,
    same_layout,
)


def newly_missing_clients(original: FileScopes, patched: FileScopes) -> Iterator[tuple[int, str]]:
    """(line, name) where a function uses a client that may be missing because of the patch."""
    comparable = same_layout(original, patched)
    for name, bindings in patched.module.bindings.items():
        if not any(_client_class(patched, b) for b in bindings):
            continue
        uses = _uses_in_functions(patched, name)
        old_late = _late_clients(original, name) if comparable else []
        new_late = _late_clients(patched, name)
        added = Counter(kind for kind, _ in new_late) - Counter(kind for kind, _ in old_late)
        places = [place for kind, place in new_late if kind in added]
        bad = {use for use in uses if any(use not in ast.walk(place) for place in places)}
        if _may_be_missing(patched, name):
            # Functions inside the `__main__` block that creates the client run after it.
            blocks = [place for (_, is_main, _), place in new_late if is_main]
            uses = [use for use in uses if _top_level(patched, use) not in blocks]
            before = Counter(_owner(original, use) for use in _uses_in_functions(original, name))
            for owner, count in Counter(_owner(patched, use) for use in uses).items():
                if not comparable or count > before[owner]:
                    bad |= {use for use in uses if _owner(patched, use) == owner}
        yield from sorted({(use.lineno, name) for use in bad})


def _client_class(scopes: FileScopes, binding: Binding) -> str | None:
    resolved = scopes.resolve(binding.value) if binding.value is not None else None
    return resolved.dotted if resolved is not None and resolved.is_instance else None


def _late_clients(scopes: FileScopes, name: str) -> list[tuple[tuple[int, bool, str], ast.AST]]:
    """((function number, in the main block, class), code that creates it) for each late client."""
    found = []
    for binding in scopes.module.bindings.get(name, []):
        created = _client_class(scopes, binding)
        function = _function(scopes, binding.node)
        top = _top_level(scopes, binding.node)
        if created is None or (function is None and always_binds(top, name)):
            continue
        kind = (_owner(scopes, binding.node), scopes.is_main_block(top), created)
        found.append((kind, function or top))
    return found


def _may_be_missing(scopes: FileScopes, name: str) -> bool:
    """Whether the name can be anything but a client after the module has been loaded."""
    bindings = scopes.module.bindings.get(name, [])
    present = False
    for stmt in scopes.tree.body:
        if always_binds(stmt, name):
            here = [b for b in bindings if _top_level(scopes, b.node) is stmt]
            present = all(_client_class(scopes, b) for b in here)
    reset = any(
        _client_class(scopes, b) is None
        and (
            _function(scopes, b.node) is not None
            or not always_binds(_top_level(scopes, b.node), name)
        )
        for b in bindings
    )
    return not present or reset


def _uses_in_functions(scopes: FileScopes, name: str) -> list[ast.Name]:
    return [
        node
        for node in ast.walk(scopes.tree)
        if isinstance(node, ast.Name)
        and node.id == name
        and isinstance(node.ctx, ast.Load)
        and _function(scopes, node) is not None
        and (found := scopes.bindings_of(node)) is not None
        and found[0] is scopes.module
    ]


def _function(scopes: FileScopes, node: ast.AST) -> ast.AST | None:
    current: ast.AST | None = node
    while current is not None and not isinstance(current, FunctionNode | ast.Lambda):
        current = scopes.parents.get(current)
    return current


def _owner(scopes: FileScopes, node: ast.AST) -> int:
    """Number of the function a node is in; the same in both files if their layout is the same."""
    function = _function(scopes, node)
    return owner_numbers(scopes)[function] if function is not None else 0


def _top_level(scopes: FileScopes, node: ast.AST) -> ast.stmt:
    while scopes.parents[node] is not scopes.tree:
        node = scopes.parents[node]
    assert isinstance(node, ast.stmt)
    return node
