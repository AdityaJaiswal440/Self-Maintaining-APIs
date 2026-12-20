"""LibCST transformer for RuleKind.RESPONSE_ATTR_ACCESS (OpenAI v0 dict -> v1 attribute access)."""

from __future__ import annotations

import libcst as cst

_RESPONSE_ATTR_KEYS = frozenset({
    "id",
    "object",
    "created",
    "model",
    "choices",
    "usage",
    "message",
    "delta",
    "role",
    "content",
    "text",
    "index",
    "finish_reason",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "function_call",
    "tool_calls",
    "name",
    "arguments",
})


def _call_is_chat_completion(call: cst.Call) -> bool:
    expr = call.func
    if isinstance(expr, cst.Attribute) and expr.attr.value == "create":
        inner = expr.value
        if isinstance(inner, cst.Attribute) and inner.attr.value == "completions":
            return True
        if isinstance(inner, cst.Attribute) and inner.attr.value == "ChatCompletion":
            return True
        if isinstance(inner, cst.Name) and inner.value in {"ChatCompletion", "CC"}:
            return True
    return False


def _root_name(expr: cst.BaseExpression) -> str | None:
    if isinstance(expr, cst.Name):
        return expr.value
    if isinstance(expr, cst.Subscript):
        return _root_name(expr.value)
    if isinstance(expr, cst.Attribute):
        return _root_name(expr.value)
    return None


class ResponseAttrAccessTransformer(cst.CSTTransformer):
    """
    Convert OpenAI v0 response subscript chains on tracked response variables into v1 attributes.
    Example: resp["choices"][0]["message"]["content"] -> resp.choices[0].message.content
    """

    def __init__(self) -> None:
        self.response_vars: set[str] = set()
        self.changed = False

    def visit_Assign(self, node: cst.Assign) -> bool:
        if isinstance(node.value, cst.Call) and _call_is_chat_completion(node.value):
            for target in node.targets:
                if isinstance(target.target, cst.Name):
                    self.response_vars.add(target.target.value)
        return True

    def visit_AnnAssign(self, node: cst.AnnAssign) -> bool:
        if (
            node.value is not None
            and isinstance(node.value, cst.Call)
            and _call_is_chat_completion(node.value)
            and isinstance(node.target, cst.Name)
        ):
            self.response_vars.add(node.target.value)
        return True

    def leave_Subscript(
        self, original_node: cst.Subscript, updated_node: cst.Subscript
    ) -> cst.BaseExpression:
        root = _root_name(updated_node.value)
        if root is None or root not in self.response_vars:
            return updated_node
        if len(updated_node.slice) != 1:
            return updated_node
        elem = updated_node.slice[0].slice
        if not isinstance(elem, cst.Index) or not isinstance(elem.value, cst.SimpleString):
            return updated_node
        key = elem.value.evaluated_value
        if isinstance(key, str) and key in _RESPONSE_ATTR_KEYS and key.isidentifier():
            self.changed = True
            return cst.Attribute(value=updated_node.value, attr=cst.Name(key))
        return updated_node
