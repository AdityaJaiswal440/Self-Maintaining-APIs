"""LibCST transformers for RENAME_KWARG, REPLACE_LITERAL, and REPLACE_API_VERSION_PIN."""

from __future__ import annotations

import libcst as cst

from patchwright.schemas import CodemodRule, RuleKind


def _dotted_expr(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        parent = _dotted_expr(node.value)
        if parent:
            return f"{parent}.{node.attr.value}"
    return None


def _replace_string_preserving_quotes(node: cst.SimpleString, new_value: str) -> cst.SimpleString:
    raw = node.value
    quote = "'" if raw.startswith("'") else '"'
    return node.with_changes(value=f"{quote}{new_value}{quote}")


class KwargAndLiteralTransformer(cst.CSTTransformer):
    """Apply RENAME_KWARG, REPLACE_LITERAL, and REPLACE_API_VERSION_PIN deterministically."""

    def __init__(
        self,
        rules: list[CodemodRule],
        *,
        target_lines: set[int] | None = None,
        line_positions: dict[cst.CSTNode, int] | None = None,
    ) -> None:
        self.rules = rules
        self.target_lines = target_lines
        self.line_positions = line_positions or {}
        self.changed = False

    def _line_of(self, node: cst.CSTNode) -> int | None:
        return self.line_positions.get(node)

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        # Restrict edits strictly to targeted call-site lines when provided
        call_line = self._line_of(original_node)
        if self.target_lines is not None and call_line not in self.target_lines:
            return updated_node

        # Skip calls that pack **kwargs (handled by Tier-B)
        if any(arg.star == "**" for arg in updated_node.args):
            return updated_node

        kwarg_rules = [r for r in self.rules if r.kind == RuleKind.RENAME_KWARG]
        literal_rules = [r for r in self.rules if r.kind == RuleKind.REPLACE_LITERAL]

        args_list = list(updated_node.args)
        local_changed = False

        for r in kwarg_rules:
            for idx, arg in enumerate(args_list):
                if arg.keyword is None:
                    continue
                if arg.keyword.value in r.drop_kwargs:
                    args_list[idx] = None  # type: ignore[call-overload]
                    local_changed = True
                elif arg.keyword.value in r.kwarg_map:
                    new_kw = r.kwarg_map[arg.keyword.value]
                    args_list[idx] = arg.with_changes(keyword=cst.Name(new_kw))
                    local_changed = True

        clean_args = [a for a in args_list if a is not None]

        for r in literal_rules:
            for idx, arg in enumerate(clean_args):
                if (
                    arg.keyword is not None
                    and arg.keyword.value == "model"
                    and isinstance(arg.value, cst.SimpleString)
                ):
                    inner = arg.value.evaluated_value
                    if isinstance(inner, str) and inner in r.kwarg_map:
                        clean_args[idx] = arg.with_changes(
                            value=_replace_string_preserving_quotes(arg.value, r.kwarg_map[inner])
                        )
                        local_changed = True

        if local_changed:
            self.changed = True
            return updated_node.with_changes(args=tuple(clean_args))
        return updated_node

    def leave_Assign(self, original_node: cst.Assign, updated_node: cst.Assign) -> cst.Assign:
        pin_rules = [r for r in self.rules if r.kind == RuleKind.REPLACE_API_VERSION_PIN]
        if not pin_rules or not isinstance(updated_node.value, cst.SimpleString):
            return updated_node
        for target in updated_node.targets:
            dotted = _dotted_expr(target.target)
            for r in pin_rules:
                if dotted and dotted == r.match_symbol and r.new_symbol:
                    self.changed = True
                    return updated_node.with_changes(
                        value=_replace_string_preserving_quotes(updated_node.value, r.new_symbol)
                    )
        return updated_node
