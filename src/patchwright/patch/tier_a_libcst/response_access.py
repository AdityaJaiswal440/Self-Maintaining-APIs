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

_RESPONSE_LINK_KEYS = _RESPONSE_ATTR_KEYS | {"function"}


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


def _is_none_literal(expr: cst.BaseExpression) -> bool:
    return isinstance(expr, cst.Name) and expr.value == "None"


def _assigned_target_names(target: cst.BaseAssignTargetExpression) -> set[str]:
    names: set[str] = set()
    if isinstance(target, cst.Name):
        names.add(target.value)
    elif isinstance(target, (cst.Tuple, cst.List)):
        for el in target.elements:
            names.update(_assigned_target_names(el.value))
    elif isinstance(target, cst.StarredElement):
        names.update(_assigned_target_names(target.value))
    return names


def _root_if_valid_response_chain(expr: cst.BaseExpression) -> str | None:
    """Return root variable name only if every link is an SDK attribute or list/int index.

    Plain dict subscripts like `r["metadata"]["name"]` or `r[x]["name"]` return None so we never
    rewrite keys behind a plain dict into attributes.
    """
    cur: cst.BaseExpression = expr
    while isinstance(cur, (cst.Subscript, cst.Attribute)):
        if isinstance(cur, cst.Attribute):
            if cur.attr.value not in _RESPONSE_LINK_KEYS:
                return None
            cur = cur.value
        else:
            if not (
                isinstance(cur.value, cst.Attribute)
                and cur.value.attr.value in {"choices", "tool_calls"}
            ):
                return None
            cur = cur.value
    if isinstance(cur, cst.Name):
        return cur.value
    return None


class ResponseAttrAccessTransformer(cst.CSTTransformer):
    """
    Convert OpenAI v0 response subscript chains on tracked response variables into v1 attributes.
    Response variables are tracked per function/module scope and invalidated on non-response
    reassignment or loop/handler bindings.
    """

    def __init__(self) -> None:
        self.scope_stack: list[set[str]] = [set()]
        self.non_response_in_scope: list[set[str]] = [set()]
        self._branch_snapshots: list[set[str]] = []
        self.changed = False

    def _current_vars(self) -> set[str]:
        return self.scope_stack[-1]

    def _push_scope(self, inherited: set[str] | None = None) -> None:
        self.scope_stack.append(set(inherited or ()))
        self.non_response_in_scope.append(set())

    def _pop_scope(self) -> None:
        if len(self.scope_stack) > 1:
            self.scope_stack.pop()
            self.non_response_in_scope.pop()

    def visit_If(self, node: cst.If) -> bool:
        self._branch_snapshots.append(set(self.non_response_in_scope[-1]))
        return True

    def leave_If(self, original_node: cst.If, updated_node: cst.If) -> cst.If:
        before = self._branch_snapshots.pop()
        tainted = self.non_response_in_scope[-1] - before
        self._current_vars().difference_update(tainted)
        return updated_node

    def visit_Try(self, node: cst.Try) -> bool:
        self._branch_snapshots.append(set(self.non_response_in_scope[-1]))
        return True

    def leave_Try(self, original_node: cst.Try, updated_node: cst.Try) -> cst.Try:
        before = self._branch_snapshots.pop()
        tainted = self.non_response_in_scope[-1] - before
        self._current_vars().difference_update(tainted)
        return updated_node

    def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
        self._push_scope()
        return True

    def leave_FunctionDef(
        self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef
    ) -> cst.FunctionDef:
        self._pop_scope()
        return updated_node

    def visit_ClassDef(self, node: cst.ClassDef) -> bool:
        self._push_scope()
        return True

    def leave_ClassDef(
        self, original_node: cst.ClassDef, updated_node: cst.ClassDef
    ) -> cst.ClassDef:
        self._pop_scope()
        return updated_node

    def visit_Lambda(self, node: cst.Lambda) -> bool:
        self._push_scope()
        return True

    def leave_Lambda(self, original_node: cst.Lambda, updated_node: cst.Lambda) -> cst.Lambda:
        self._pop_scope()
        return updated_node

    def _comp_target_names(self, comp_for: cst.CompFor) -> set[str]:
        names: set[str] = set()
        cur: cst.CompFor | None = comp_for
        while cur is not None:
            names.update(_assigned_target_names(cur.target))
            cur = cur.inner_for_in
        return names

    def visit_ListComp(self, node: cst.ListComp) -> bool:
        self._push_scope(self._current_vars() - self._comp_target_names(node.for_in))
        return True

    def leave_ListComp(
        self, original_node: cst.ListComp, updated_node: cst.ListComp
    ) -> cst.ListComp:
        self._pop_scope()
        return updated_node

    def visit_SetComp(self, node: cst.SetComp) -> bool:
        self._push_scope(self._current_vars() - self._comp_target_names(node.for_in))
        return True

    def leave_SetComp(self, original_node: cst.SetComp, updated_node: cst.SetComp) -> cst.SetComp:
        self._pop_scope()
        return updated_node

    def visit_DictComp(self, node: cst.DictComp) -> bool:
        self._push_scope(self._current_vars() - self._comp_target_names(node.for_in))
        return True

    def leave_DictComp(
        self, original_node: cst.DictComp, updated_node: cst.DictComp
    ) -> cst.DictComp:
        self._pop_scope()
        return updated_node

    def visit_GeneratorExp(self, node: cst.GeneratorExp) -> bool:
        self._push_scope(self._current_vars() - self._comp_target_names(node.for_in))
        return True

    def leave_GeneratorExp(
        self, original_node: cst.GeneratorExp, updated_node: cst.GeneratorExp
    ) -> cst.GeneratorExp:
        self._pop_scope()
        return updated_node

    def visit_For(self, node: cst.For) -> bool:
        for name in _assigned_target_names(node.target):
            self._current_vars().discard(name)
            self.non_response_in_scope[-1].add(name)
        return True

    def visit_Assign(self, node: cst.Assign) -> bool:
        is_resp = isinstance(node.value, cst.Call) and _call_is_chat_completion(node.value)
        is_none = _is_none_literal(node.value)
        for target in node.targets:
            names = _assigned_target_names(target.target)
            if is_resp and isinstance(target.target, cst.Name):
                name = target.target.value
                # If a branch after another non-None assignment exists later, leave_Assign/later assign clears it.
                self._current_vars().add(name)
            elif is_none:
                # Assigning None does not invalidate a None-or-response variable
                continue
            else:
                for n in names:
                    self._current_vars().discard(n)
                    self.non_response_in_scope[-1].add(n)
        return True

    def visit_AnnAssign(self, node: cst.AnnAssign) -> bool:
        names = _assigned_target_names(node.target)
        if node.value is not None and isinstance(node.value, cst.Call) and _call_is_chat_completion(
            node.value
        ):
            for n in names:
                self._current_vars().add(n)
        elif node.value is not None and _is_none_literal(node.value):
            pass
        else:
            for n in names:
                self._current_vars().discard(n)
                self.non_response_in_scope[-1].add(n)
        return True

    def visit_AugAssign(self, node: cst.AugAssign) -> bool:
        for n in _assigned_target_names(node.target):
            self._current_vars().discard(n)
            self.non_response_in_scope[-1].add(n)
        return True

    def visit_Del(self, node: cst.Del) -> bool:
        for n in _assigned_target_names(node.target):
            self._current_vars().discard(n)
        return True

    def leave_Subscript(
        self, original_node: cst.Subscript, updated_node: cst.Subscript
    ) -> cst.BaseExpression:
        root = _root_if_valid_response_chain(updated_node.value)
        if root is None or root not in self._current_vars():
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
