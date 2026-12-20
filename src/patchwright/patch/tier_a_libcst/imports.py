"""LibCST transformer for RuleKind.RENAME_IMPORT (e.g., openai.error.X -> openai.X)."""

from __future__ import annotations

import libcst as cst

from patchwright.schemas import CodemodRule


def _dotted_expr(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        parent = _dotted_expr(node.value)
        if parent:
            return f"{parent}.{node.attr.value}"
    return None


def _build_attr_chain(dotted: str) -> cst.BaseExpression:
    parts = dotted.split(".")
    expr: cst.BaseExpression = cst.Name(parts[0])
    for part in parts[1:]:
        expr = cst.Attribute(value=expr, attr=cst.Name(part))
    return expr


class RenameImportTransformer(cst.CSTTransformer):
    """Rewrite legacy submodule imports and qualified references cleanly."""

    def __init__(self, rules: list[CodemodRule]) -> None:
        self.rules = rules
        self.changed = False
        # Exact full symbol map: "openai.error.RateLimitError" -> "openai.RateLimitError"
        self.symbol_map: dict[str, str] = {
            r.match_symbol: r.new_symbol
            for r in rules
            if r.new_symbol
        }
        # Module-level prefix map: "openai.error" -> "openai"
        self.module_map: dict[str, str] = {}
        for old_sym, new_sym in self.symbol_map.items():
            if "." in old_sym and "." in new_sym:
                old_mod, old_leaf = old_sym.rsplit(".", 1)
                new_mod, new_leaf = new_sym.rsplit(".", 1)
                if old_leaf == new_leaf and old_mod != new_mod:
                    self.module_map[old_mod] = new_mod

    def leave_Import(
        self, original_node: cst.Import, updated_node: cst.Import
    ) -> cst.Import:
        new_names: list[cst.ImportAlias] = []
        changed = False
        for alias in updated_node.names:
            dotted = _dotted_expr(alias.name)
            if dotted and dotted in self.module_map:
                new_mod = self.module_map[dotted]
                new_names.append(alias.with_changes(name=_build_attr_chain(new_mod)))
                changed = True
            else:
                new_names.append(alias)
        if changed:
            self.changed = True
            return updated_node.with_changes(names=tuple(new_names))
        return updated_node

    def leave_ImportFrom(
        self, original_node: cst.ImportFrom, updated_node: cst.ImportFrom
    ) -> cst.ImportFrom:
        if updated_node.module is None:
            return updated_node
        mod_name = _dotted_expr(updated_node.module)
        if not mod_name or mod_name not in self.module_map:
            return updated_node
        # Only rewrite if imported names match a mapped symbol (or whole module mapped)
        if isinstance(updated_node.names, cst.ImportStar):
            return updated_node
        matches = any(
            f"{mod_name}.{alias.name.value}" in self.symbol_map
            for alias in updated_node.names
            if isinstance(alias.name, cst.Name)
        )
        if matches:
            self.changed = True
            return updated_node.with_changes(
                module=_build_attr_chain(self.module_map[mod_name])
            )
        return updated_node

    def leave_Attribute(
        self, original_node: cst.Attribute, updated_node: cst.Attribute
    ) -> cst.BaseExpression:
        dotted = _dotted_expr(updated_node)
        if dotted and dotted in self.symbol_map:
            self.changed = True
            return _build_attr_chain(self.symbol_map[dotted])
        return updated_node
