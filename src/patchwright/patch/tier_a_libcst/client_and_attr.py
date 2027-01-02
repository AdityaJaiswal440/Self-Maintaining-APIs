"""LibCST transformer for RENAME_ATTR_PATH and GLOBAL_TO_CLIENT (e.g. OpenAI v0 -> v1)."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field

import libcst as cst
from libcst.codemod import CodemodContext
from libcst.codemod.visitors import AddImportsVisitor, RemoveImportsVisitor

from patchwright.schemas import CodemodRule

_REQUEST_OPTIONS = frozenset({
    "api_key",
    "content_type",
    "headers",
    "idempotency_key",
    "max_network_retries",
    "stripe_account",
    "stripe_context",
    "stripe_version",
})

# Module-level SDK settings that must carry over into OpenAI(...) / StripeClient(...)
_SDK_SETTING_KWARG_MAP: dict[str, dict[str, str]] = {
    "stripe": {
        "api_version": "stripe_version",
        "max_network_retries": "max_network_retries",
    },
    "openai": {
        "organization": "organization",
        "api_base": "base_url",
        "base_url": "base_url",
    },
}


def _dotted(expr: cst.BaseExpression) -> str | None:
    if isinstance(expr, cst.Name):
        return expr.value
    if isinstance(expr, cst.Attribute):
        parent = _dotted(expr.value)
        if parent:
            return f"{parent}.{expr.attr.value}"
    return None


def _build_attr(dotted: str) -> cst.BaseExpression:
    parts = dotted.split(".")
    cur: cst.BaseExpression = cst.Name(parts[0])
    for p in parts[1:]:
        cur = cst.Attribute(value=cur, attr=cst.Name(p))
    return cur


def _extract_module_aliases(module: cst.Module) -> tuple[dict[str, str], dict[str, str]]:
    """Return (alias -> canonical, openAI_constructor_names -> canonical)."""
    aliases: dict[str, str] = {}
    client_ctors: dict[str, str] = {}
    for stmt in module.body:
        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for item in stmt.body:
            if isinstance(item, cst.Import):
                for al in item.names:
                    if isinstance(al.name, cst.Name | cst.Attribute):
                        full = _dotted(al.name)
                        if not full:
                            continue
                        asname = (
                            al.asname.name.value
                            if al.asname and isinstance(al.asname.name, cst.Name)
                            else full.split(".")[0]
                        )
                        aliases[asname] = full if al.asname else full.split(".")[0]
            elif isinstance(item, cst.ImportFrom) and item.module is not None:
                mod_name = _dotted(item.module)
                if not mod_name or isinstance(item.names, cst.ImportStar):
                    continue
                for al in item.names:
                    if not isinstance(al.name, cst.Name):
                        continue
                    orig = al.name.value
                    asname = (
                        al.asname.name.value
                        if al.asname and isinstance(al.asname.name, cst.Name)
                        else orig
                    )
                    full = f"{mod_name}.{orig}"
                    aliases[asname] = full
                    if full in {"openai.OpenAI", "openai.AsyncOpenAI", "stripe.StripeClient"}:
                        client_ctors[asname] = full
    return aliases, client_ctors


def _module_uses_name(module: cst.Module, name: str) -> bool:
    """Return True if non-import code in module references `name`."""

    class _RefFinder(cst.CSTVisitor):
        def __init__(self) -> None:
            self.found = False
            self._in_import = False

        def visit_Import(self, node: cst.Import) -> bool:
            self._in_import = True
            return True

        def leave_Import(self, original_node: cst.Import) -> None:
            self._in_import = False

        def visit_ImportFrom(self, node: cst.ImportFrom) -> bool:
            self._in_import = True
            return True

        def leave_ImportFrom(self, original_node: cst.ImportFrom) -> None:
            self._in_import = False

        def visit_Name(self, node: cst.Name) -> None:
            if not self._in_import and node.value == name:
                self.found = True

    finder = _RefFinder()
    module.visit(finder)
    return finder.found


def _is_safe_hoist_expr(expr: cst.BaseExpression) -> bool:
    """Return True when `expr` is a literal or os.environ / os.getenv lookup safe after imports."""
    if isinstance(expr, (cst.SimpleString, cst.ConcatenatedString, cst.Integer, cst.Float)):
        return True
    if isinstance(expr, cst.Subscript):
        val = _dotted(expr.value)
        if val == "os.environ" and len(expr.slice) == 1:
            elem = expr.slice[0].slice
            return isinstance(elem, cst.Index) and isinstance(elem.value, cst.SimpleString)
    if isinstance(expr, cst.Call):
        fn = _dotted(expr.func)
        if fn in {"os.environ.get", "os.getenv"} and all(
            isinstance(a.value, cst.SimpleString) for a in expr.args
        ):
            return True
    return False


def _expr_uses_os(expr: cst.BaseExpression) -> bool:
    class _OsCheck(cst.CSTVisitor):
        def __init__(self) -> None:
            self.uses_os = False

        def visit_Name(self, node: cst.Name) -> None:
            if node.value == "os":
                self.uses_os = True

    v = _OsCheck()
    expr.visit(v)
    return v.uses_os


@dataclass
class _ModulePrescan:
    """Pre-scanned top-level and nested SDK auth keys and settings."""

    first_attr_call_idx: int | None = None
    top_keys: dict[str, tuple[int, cst.BaseExpression]] = field(default_factory=dict)
    nested_key_vendors: set[str] = field(default_factory=set)
    # vendor -> list of (stmt_idx, kwarg_name, value_expr, raw_attr)
    top_settings: dict[str, list[tuple[int, str, cst.BaseExpression, str]]] = field(
        default_factory=dict
    )
    nested_setting_vendors: set[str] = field(default_factory=set)
    lifted_key_stmts: set[int] = field(default_factory=set)
    lifted_setting_stmts: set[int] = field(default_factory=set)


def _prescan_module(
    module: cst.Module,
    *,
    aliases: dict[str, str],
    attr_rules: list[CodemodRule],
    global_rules: list[CodemodRule],
    line_positions: dict[cst.CSTNode, int],
    target_lines: set[int] | None,
) -> _ModulePrescan:
    info = _ModulePrescan()
    attr_symbols = {r.match_symbol for r in attr_rules}
    global_symbols = {r.match_symbol for r in global_rules}

    def _resolve(dotted: str | None) -> str | None:
        if not dotted:
            return None
        parts = dotted.split(".")
        head = aliases.get(parts[0])
        return ".".join([head, *parts[1:]]) if head else dotted

    # 1. Inspect direct top-level statements in module.body
    for idx, stmt in enumerate(module.body):
        # Record first statement index containing any matching attr call
        class _CallProbe(cst.CSTVisitor):
            def __init__(self) -> None:
                self.found = False

            def visit_Call(self, node: cst.Call) -> bool:
                ln = line_positions.get(node)
                if target_lines is not None and ln not in target_lines:
                    return True
                res = _resolve(_dotted(node.func))
                if res in attr_symbols:
                    self.found = True
                return True

        cp = _CallProbe()
        stmt.visit(cp)
        if cp.found and info.first_attr_call_idx is None:
            info.first_attr_call_idx = idx

        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for item in stmt.body:
            if not isinstance(item, cst.Assign) or len(item.targets) != 1:
                continue
            target_resolved = _resolve(_dotted(item.targets[0].target))
            if not target_resolved:
                continue
            if target_resolved in global_symbols and target_resolved.endswith(".api_key"):
                vendor = target_resolved.split(".", 1)[0]
                info.top_keys[vendor] = (idx, item.value)
            elif "." in target_resolved:
                vendor, attr_name = target_resolved.split(".", 1)
                kw = _SDK_SETTING_KWARG_MAP.get(vendor, {}).get(attr_name)
                if kw is not None:
                    info.top_settings.setdefault(vendor, []).append(
                        (idx, kw, item.value, target_resolved)
                    )

    # 2. Inspect nested blocks (functions, if/main, classes, etc.) for global api_key or settings
    top_assign_nodes: set[cst.Assign] = {
        item
        for stmt in module.body
        if isinstance(stmt, cst.SimpleStatementLine)
        for item in stmt.body
        if isinstance(item, cst.Assign)
    }

    class _NestedScanner(cst.CSTVisitor):
        def visit_Assign(self, node: cst.Assign) -> bool:
            if node in top_assign_nodes or len(node.targets) != 1:
                return True
            target_resolved = _resolve(_dotted(node.targets[0].target))
            if not target_resolved or "." not in target_resolved:
                return True
            vendor, attr_name = target_resolved.split(".", 1)
            if vendor in {"openai", "stripe"}:
                if attr_name in {"api_key", "api_key_path"}:
                    info.nested_key_vendors.add(vendor)
                elif attr_name in _SDK_SETTING_KWARG_MAP.get(vendor, {}):
                    info.nested_setting_vendors.add(vendor)
            return True

        def visit_AnnAssign(self, node: cst.AnnAssign) -> bool:
            target_resolved = _resolve(_dotted(node.target))
            if target_resolved and "." in target_resolved:
                vendor, attr_name = target_resolved.split(".", 1)
                if vendor in {"openai", "stripe"} and attr_name in {"api_key", "api_key_path"}:
                    info.nested_key_vendors.add(vendor)
            return True

        def visit_Call(self, node: cst.Call) -> bool:
            if isinstance(node.func, cst.Name) and node.func.value == "setattr" and node.args:
                target = _resolve(_dotted(node.args[0].value))
                if target in {"openai", "stripe"}:
                    info.nested_key_vendors.add(target)
            return True

    module.visit(_NestedScanner())
    return info


class _ClientAttrRewriter(cst.CSTTransformer):
    """Rewrite legacy static SDK calls and global api_key assignments."""

    def __init__(
        self,
        *,
        attr_rules: list[CodemodRule],
        global_rules: list[CodemodRule],
        aliases: dict[str, str],
        client_ctors: dict[str, str],
        line_positions: dict[cst.CSTNode, int],
        target_lines: set[int] | None,
        module_client_name: str,
        hoisted_key: tuple[str, cst.BaseExpression] | None = None,
        top_key_vendors: AbstractSet[str] = frozenset(),
        attached_settings: Sequence[tuple[str, cst.BaseExpression]] = (),
        removed_assign_targets: AbstractSet[str] = frozenset(),
    ) -> None:
        self.attr_rules = attr_rules
        self.global_rules = global_rules
        self.aliases = aliases
        self.client_ctors = client_ctors
        self.line_positions = line_positions
        self.target_lines = target_lines
        self.module_client_name = module_client_name
        self.hoisted_key = hoisted_key
        self.top_key_vendors = set(top_key_vendors)
        self.attached_settings = list(attached_settings)
        self.removed_assign_targets = set(removed_assign_targets)
        self.class_client_stack: list[str | None] = []
        self.changed = False
        self.inserted_client_from_global = False
        self.needs_openai_client_import = False
        self.needs_stripe_client_import = False
        self.needs_module_client_decl = False
        self.module_client_vendor: str = hoisted_key[0] if hoisted_key else "openai"

    def _find_class_client(self, class_node: cst.ClassDef) -> str | None:
        for stmt in ast_walk_class(class_node):
            if isinstance(stmt, cst.Assign) and isinstance(stmt.value, cst.Call):
                callee = _dotted(stmt.value.func)
                resolved = self.aliases.get(callee, callee) if callee else None
                if resolved in {"openai.OpenAI", "openai.AsyncOpenAI", "stripe.StripeClient"}:
                    for t in stmt.targets:
                        target_str = _dotted(t.target)
                        if target_str and target_str.startswith("self."):
                            return target_str
        return None

    def visit_ClassDef(self, node: cst.ClassDef) -> bool:
        self.class_client_stack.append(self._find_class_client(node))
        return True

    def leave_ClassDef(
        self, original_node: cst.ClassDef, updated_node: cst.ClassDef
    ) -> cst.ClassDef:
        self.class_client_stack.pop()
        return updated_node

    def _active_client_expr(self) -> str:
        for cls_client in reversed(self.class_client_stack):
            if cls_client is not None:
                return cls_client
        return self.module_client_name

    def _resolve_alias_chain(self, dotted: str) -> str:
        parts = dotted.split(".")
        head = self.aliases.get(parts[0])
        if head:
            return ".".join([head, *parts[1:]])
        return dotted

    def leave_SimpleStatementLine(
        self,
        original_node: cst.SimpleStatementLine,
        updated_node: cst.SimpleStatementLine,
    ) -> cst.SimpleStatementLine | cst.RemovalSentinel:
        if (
            self.removed_assign_targets
            and len(updated_node.body) == 1
            and isinstance(updated_node.body[0], cst.Assign)
            and len(updated_node.body[0].targets) == 1
        ):
            target_dotted = _dotted(updated_node.body[0].targets[0].target)
            if target_dotted and self._resolve_alias_chain(target_dotted) in self.removed_assign_targets:
                self.changed = True
                return cst.RemoveFromParent()
        return updated_node

    def leave_Assign(self, original_node: cst.Assign, updated_node: cst.Assign) -> cst.Assign:
        if not self.global_rules or len(updated_node.targets) != 1:
            return updated_node
        target_dotted = _dotted(updated_node.targets[0].target)
        if not target_dotted:
            return updated_node
        resolved_target = self._resolve_alias_chain(target_dotted)
        # If this key assignment is lifted into the top declaration, remove it in leave_SimpleStatementLine
        if resolved_target in self.removed_assign_targets:
            return updated_node
        for rule in self.global_rules:
            if resolved_target == rule.match_symbol:
                is_stripe = rule.match_symbol.startswith("stripe.") or (
                    rule.new_symbol or ""
                ).startswith("StripeClient")
                ctor_name = "StripeClient" if is_stripe else "OpenAI"
                self.changed = True
                self.inserted_client_from_global = True
                if is_stripe:
                    self.needs_stripe_client_import = True
                    self.module_client_vendor = "stripe"
                else:
                    self.needs_openai_client_import = True
                args = [
                    cst.Arg(
                        keyword=cst.Name("api_key"),
                        value=updated_node.value,
                        equal=cst.AssignEqual(
                            whitespace_before=cst.SimpleWhitespace(""),
                            whitespace_after=cst.SimpleWhitespace(""),
                        ),
                    )
                ]
                for kw_name, kw_val in self.attached_settings:
                    args.append(
                        cst.Arg(
                            keyword=cst.Name(kw_name),
                            value=kw_val,
                            equal=cst.AssignEqual(
                                whitespace_before=cst.SimpleWhitespace(""),
                                whitespace_after=cst.SimpleWhitespace(""),
                            ),
                        )
                    )
                new_call = cst.Call(func=cst.Name(ctor_name), args=tuple(args))
                return updated_node.with_changes(
                    targets=[cst.AssignTarget(target=cst.Name(self.module_client_name))],
                    value=new_call,
                )
        return updated_node

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        call_line = self.line_positions.get(original_node)
        if self.target_lines is not None and call_line not in self.target_lines:
            return updated_node
        if any(arg.star in {"*", "**"} for arg in updated_node.args):
            return updated_node

        dotted = _dotted(updated_node.func)
        if not dotted:
            return updated_node
        resolved = self._resolve_alias_chain(dotted)

        for rule in self.attr_rules:
            if resolved == rule.match_symbol and rule.new_symbol:
                wrap_params = "wrap_kwargs_in_params" in rule.preconditions
                if wrap_params and any(arg.keyword is None for arg in updated_node.args):
                    continue

                client_expr = self._active_client_expr()
                new_target = rule.new_symbol
                is_stripe = rule.match_symbol.startswith("stripe.")
                if new_target.startswith("client."):
                    new_target = f"{client_expr}.{new_target[len('client.'):]}"
                    if (
                        client_expr == self.module_client_name
                        and not self.inserted_client_from_global
                        and ("stripe" if is_stripe else "openai") not in self.top_key_vendors
                    ):
                        self.needs_module_client_decl = True
                        if is_stripe:
                            self.needs_stripe_client_import = True
                            self.module_client_vendor = "stripe"
                        else:
                            self.needs_openai_client_import = True

                new_args: list[cst.Arg] = []
                for arg in updated_node.args:
                    if arg.keyword is not None and arg.keyword.value in rule.drop_kwargs:
                        continue
                    if arg.keyword is not None and arg.keyword.value in rule.kwarg_map:
                        new_args.append(
                            arg.with_changes(keyword=cst.Name(rule.kwarg_map[arg.keyword.value]))
                        )
                    else:
                        new_args.append(arg)

                if wrap_params:
                    groups: dict[str, list[cst.DictElement]] = {"params": [], "options": []}
                    for a in new_args:
                        if a.keyword is not None:
                            group = "options" if a.keyword.value in _REQUEST_OPTIONS else "params"
                            key = cst.SimpleString(f'"{a.keyword.value}"')
                            groups[group].append(cst.DictElement(key=key, value=a.value))
                    final_args = tuple(
                        cst.Arg(
                            keyword=cst.Name(group),
                            value=cst.Dict(elements=elements),
                            equal=cst.AssignEqual(
                                whitespace_before=cst.SimpleWhitespace(""),
                                whitespace_after=cst.SimpleWhitespace(""),
                            ),
                        )
                        for group, elements in groups.items()
                        if elements or group == "params"
                    )
                else:
                    final_args = tuple(new_args)

                self.changed = True
                return updated_node.with_changes(
                    func=_build_attr(new_target),
                    args=final_args,
                )
        return updated_node


def ast_walk_class(class_node: cst.ClassDef) -> list[cst.CSTNode]:
    collected: list[cst.CSTNode] = []

    class _Collector(cst.CSTVisitor):
        def visit_Assign(self, node: cst.Assign) -> bool:
            collected.append(node)
            return False

    class_node.visit(_Collector())
    return collected


def _find_existing_module_client(
    module: cst.Module, aliases: dict[str, str]
) -> str | None:
    for stmt in module.body:
        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for item in stmt.body:
            if isinstance(item, cst.Assign) and isinstance(item.value, cst.Call):
                callee = _dotted(item.value.func)
                resolved = aliases.get(callee, callee) if callee else None
                if (
                    resolved in {"openai.OpenAI", "openai.AsyncOpenAI", "stripe.StripeClient"}
                    and len(item.targets) == 1
                    and isinstance(item.targets[0].target, cst.Name)
                ):
                    return item.targets[0].target.value
    return None


def _is_import_stmt(stmt: cst.BaseStatement) -> bool:
    return isinstance(stmt, cst.SimpleStatementLine) and any(
        isinstance(item, (cst.Import, cst.ImportFrom)) for item in stmt.body
    )


def _import_top_module(stmt: cst.SimpleStatementLine) -> str | None:
    for item in stmt.body:
        if isinstance(item, cst.Import):
            for al in item.names:
                d = _dotted(al.name)
                if d:
                    return d.split(".")[0]
        elif isinstance(item, cst.ImportFrom) and item.module is not None:
            d = _dotted(item.module)
            if d:
                return d.split(".")[0]
    return None


def _normalize_import_block(module: cst.Module) -> cst.Module:
    """Group top-level imports cleanly (1 blank line between stdlib and non-stdlib groups)."""
    body = list(module.body)
    seen_first_import = False
    prev_is_stdlib: bool | None = None
    for idx, stmt in enumerate(body):
        if _is_import_stmt(stmt) and isinstance(stmt, cst.SimpleStatementLine):
            top = _import_top_module(stmt)
            is_stdlib = top in sys.stdlib_module_names if top else False
            if seen_first_import and _is_import_stmt(body[idx - 1]):
                if prev_is_stdlib is not None and prev_is_stdlib != is_stdlib:
                    body[idx] = stmt.with_changes(leading_lines=[cst.EmptyLine()])
                elif stmt.leading_lines:
                    body[idx] = stmt.with_changes(leading_lines=[])
            elif not seen_first_import and idx == 1 and len(stmt.leading_lines) > 1:
                body[idx] = stmt.with_changes(leading_lines=[cst.EmptyLine()])
            seen_first_import = True
            prev_is_stdlib = is_stdlib
    return module.with_changes(body=tuple(body))


def _insert_client_after_imports(
    module: cst.Module, client_name: str, call_node: cst.Call
) -> cst.Module:
    body = list(module.body)
    last_import_idx = -1
    for idx, stmt in enumerate(body):
        if _is_import_stmt(stmt):
            last_import_idx = idx
    assign = cst.Assign(
        targets=[cst.AssignTarget(target=cst.Name(client_name))],
        value=call_node,
    )
    decl = cst.SimpleStatementLine(body=[assign], leading_lines=[cst.EmptyLine()])
    insert_at = last_import_idx + 1
    body.insert(insert_at, decl)
    return module.with_changes(body=tuple(body))


def _is_main_if(node: cst.If) -> bool:
    test = node.test
    if not isinstance(test, cst.Comparison) or len(test.comparisons) != 1:
        return False
    comp = test.comparisons[0]
    if not isinstance(comp.operator, cst.Equal):
        return False
    left = _dotted(test.left) if isinstance(test.left, (cst.Name, cst.Attribute)) else None
    right = (
        _dotted(comp.comparator)
        if isinstance(comp.comparator, (cst.Name, cst.Attribute))
        else None
    )
    l_lit = test.left.evaluated_value if isinstance(test.left, cst.SimpleString) else None
    r_lit = (
        comp.comparator.evaluated_value
        if isinstance(comp.comparator, cst.SimpleString)
        else None
    )
    return (left == "__name__" and r_lit == "__main__") or (
        right == "__name__" and l_lit == "__main__"
    )


def _has_uncovered_nested_key_call(
    module: cst.Module,
    *,
    aliases: dict[str, str],
    attr_rules: list[CodemodRule],
    line_positions: dict[cst.CSTNode, int],
    target_lines: set[int] | None,
    nested_vendors: set[str],
    top_key_vendors: set[str],
) -> bool:
    """Return True if a nested `api_key` cannot safely cover every migrated SDK call."""
    attr_symbols = {r.match_symbol for r in attr_rules}

    def _resolve(dotted: str | None) -> str | None:
        if not dotted:
            return None
        parts = dotted.split(".")
        head = aliases.get(parts[0])
        return ".".join([head, *parts[1:]]) if head else dotted

    # Map vendor -> list of (container_scope_nodes_id_set, assign_line, reliable_bool)
    key_sites: dict[str, list[tuple[frozenset[int], int, bool]]] = {}
    call_sites: list[tuple[str, frozenset[int], int]] = []

    class _ScopeWalker(cst.CSTVisitor):
        def __init__(self) -> None:
            # Track active non-conditional-branch containers (FunctionDef / __main__ If)
            self.scope_ids: list[int] = []
            self.conditional_depth = 0

        def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
            self.scope_ids.append(id(node))
            return True

        def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
            self.scope_ids.pop()

        def visit_ClassDef(self, node: cst.ClassDef) -> bool:
            self.scope_ids.append(id(node))
            return True

        def leave_ClassDef(self, original_node: cst.ClassDef) -> None:
            self.scope_ids.pop()

        def visit_If(self, node: cst.If) -> bool:
            if _is_main_if(node) and self.conditional_depth == 0:
                self.scope_ids.append(id(node))
            else:
                self.conditional_depth += 1
            return True

        def leave_If(self, original_node: cst.If) -> None:
            if _is_main_if(original_node) and self.conditional_depth == 0:
                self.scope_ids.pop()
            else:
                self.conditional_depth -= 1

        def visit_Assign(self, node: cst.Assign) -> bool:
            if len(node.targets) != 1:
                return True
            target_res = _resolve(_dotted(node.targets[0].target))
            if not target_res or "." not in target_res:
                return True
            vendor, attr = target_res.split(".", 1)
            if vendor in nested_vendors and attr in {"api_key", "api_key_path"}:
                ln = line_positions.get(node, 0)
                reliable = self.conditional_depth == 0 and bool(self.scope_ids)
                key_sites.setdefault(vendor, []).append(
                    (frozenset(self.scope_ids), ln, reliable)
                )
            return True

        def visit_Call(self, node: cst.Call) -> bool:
            if isinstance(node.func, cst.Name) and node.func.value == "setattr" and node.args:
                t = _resolve(_dotted(node.args[0].value))
                if t in nested_vendors:
                    ln = line_positions.get(node, 0)
                    key_sites.setdefault(t, []).append((frozenset(), ln, False))
                return True
            ln = line_positions.get(node)
            if target_lines is not None and ln not in target_lines:
                return True
            res = _resolve(_dotted(node.func))
            if res in attr_symbols:
                vendor = res.split(".", 1)[0]
                call_sites.append((vendor, frozenset(self.scope_ids), ln or 0))
            return True

    module.visit(_ScopeWalker())

    for vendor, c_scopes, c_line in call_sites:
        if vendor not in nested_vendors:
            continue
        sites = key_sites.get(vendor, [])
        if any(not rel for _, _, rel in sites):
            return True
        if vendor in top_key_vendors:
            # Main/function overrides module key
            return True
        covered = any(
            k_scopes and k_scopes.issubset(c_scopes) and k_line < c_line
            for k_scopes, k_line, _ in sites
        )
        if not covered:
            return True
    return False


def apply_client_and_attr_rules(
    module: cst.Module,
    *,
    attr_rules: list[CodemodRule],
    global_rules: list[CodemodRule],
    line_positions: dict[cst.CSTNode, int],
    target_lines: set[int] | None,
) -> tuple[cst.Module, bool]:
    """Apply RENAME_ATTR_PATH and GLOBAL_TO_CLIENT losslessly with auth & settings pre-scan."""
    aliases, client_ctors = _extract_module_aliases(module)
    existing_client = _find_existing_module_client(module, aliases)
    if existing_client and global_rules:
        return module, False
    client_name = existing_client or "client"

    prescan = _prescan_module(
        module,
        aliases=aliases,
        attr_rules=attr_rules,
        global_rules=global_rules,
        line_positions=line_positions,
        target_lines=target_lines,
    )

    # Guard: if api_key is only mutated in a nested block (e.g. setup(), if __name__ == '__main__')
    # check whether ALL matching SDK calls live inside that same block after the assignment.
    if prescan.nested_key_vendors:
        uncovered_nested_call = _has_uncovered_nested_key_call(
            module,
            aliases=aliases,
            attr_rules=attr_rules,
            line_positions=line_positions,
            target_lines=target_lines,
            nested_vendors=prescan.nested_key_vendors,
            top_key_vendors=set(prescan.top_keys.keys()),
        )
        if existing_client is None and uncovered_nested_call:
            return module, False

    hoisted_key: tuple[str, cst.BaseExpression] | None = None
    removed_assign_targets: set[str] = set()
    attached_settings: list[tuple[str, cst.BaseExpression]] = []
    target_vendors = {r.match_symbol.split(".", 1)[0] for r in [*attr_rules, *global_rules]}
    top_key_vendors = set(prescan.top_keys.keys())

    for vendor in sorted(target_vendors):
        if vendor in prescan.top_keys:
            key_idx, key_expr = prescan.top_keys[vendor]
            # Check if a top-level statement before `key_idx` executes an attr call directly (not inside `def`)
            direct_call_before_key = False
            for idx in range(key_idx):
                stmt = module.body[idx]
                if isinstance(stmt, (cst.FunctionDef, cst.ClassDef)):
                    continue
                class _DirectProbe(cst.CSTVisitor):
                    def __init__(self, target_vendor: str = vendor) -> None:
                        self.hit = False
                        self.target_prefix = f"{target_vendor}."

                    def visit_Call(self, node: cst.Call) -> bool:
                        ln = line_positions.get(node)
                        if target_lines is not None and ln not in target_lines:
                            return True
                        d = _dotted(node.func)
                        if d:
                            parts = d.split(".")
                            head = aliases.get(parts[0])
                            res = ".".join([head, *parts[1:]]) if head else d
                            if res in {r.match_symbol for r in attr_rules} and res.startswith(
                                self.target_prefix
                            ):
                                self.hit = True
                        return True

                dp = _DirectProbe()
                stmt.visit(dp)
                if dp.hit:
                    direct_call_before_key = True
                    break

            if direct_call_before_key:
                if not _is_safe_hoist_expr(key_expr):
                    return module, False
                hoisted_key = (vendor, key_expr)
                removed_assign_targets.add(f"{vendor}.api_key")

        for _s_idx, kw_name, val_expr, raw_attr in prescan.top_settings.get(vendor, []):
            if _is_safe_hoist_expr(val_expr) and attr_rules:
                attached_settings.append((kw_name, val_expr))
                removed_assign_targets.add(raw_attr)

    rewriter = _ClientAttrRewriter(
        attr_rules=attr_rules,
        global_rules=global_rules,
        aliases=aliases,
        client_ctors=client_ctors,
        line_positions=line_positions,
        target_lines=target_lines,
        module_client_name=client_name,
        hoisted_key=hoisted_key,
        top_key_vendors=top_key_vendors,
        attached_settings=attached_settings if (attr_rules and (global_rules or hoisted_key or existing_client is None)) else (),
        removed_assign_targets=removed_assign_targets if (global_rules or hoisted_key) else frozenset(),
    )
    updated = module.visit(rewriter)
    if not rewriter.changed:
        return module, False

    if (rewriter.needs_module_client_decl or hoisted_key is not None) and existing_client is None and not rewriter.inserted_client_from_global:
        vendor = hoisted_key[0] if hoisted_key else rewriter.module_client_vendor
        ctor_name = "StripeClient" if vendor == "stripe" else "OpenAI"
        args: list[cst.Arg] = []
        needs_os_fallback = False
        if hoisted_key is not None:
            args.append(
                cst.Arg(
                    keyword=cst.Name("api_key"),
                    value=hoisted_key[1],
                    equal=cst.AssignEqual(
                        whitespace_before=cst.SimpleWhitespace(""),
                        whitespace_after=cst.SimpleWhitespace(""),
                    ),
                )
            )
            needs_os_fallback = _expr_uses_os(hoisted_key[1])
        elif vendor == "stripe":
            needs_os_fallback = True
            args.append(
                cst.Arg(
                    keyword=cst.Name("api_key"),
                    value=cst.parse_expression('os.environ.get("STRIPE_API_KEY", "")'),
                    equal=cst.AssignEqual(
                        whitespace_before=cst.SimpleWhitespace(""),
                        whitespace_after=cst.SimpleWhitespace(""),
                    ),
                )
            )
        for kw_name, kw_val in attached_settings:
            args.append(
                cst.Arg(
                    keyword=cst.Name(kw_name),
                    value=kw_val,
                    equal=cst.AssignEqual(
                        whitespace_before=cst.SimpleWhitespace(""),
                        whitespace_after=cst.SimpleWhitespace(""),
                    ),
                )
            )
            needs_os_fallback = needs_os_fallback or _expr_uses_os(kw_val)

        if vendor == "stripe":
            rewriter.needs_stripe_client_import = True
        else:
            rewriter.needs_openai_client_import = True
        call_node = cst.Call(func=cst.Name(ctor_name), args=tuple(args))
        updated = _insert_client_after_imports(updated, client_name, call_node=call_node)
        if needs_os_fallback and "os" not in aliases:
            os_ctx = CodemodContext()
            AddImportsVisitor.add_needed_import(os_ctx, "os")
            updated = AddImportsVisitor(os_ctx).transform_module(updated)

    if rewriter.needs_openai_client_import:
        ctx = CodemodContext()
        AddImportsVisitor.add_needed_import(ctx, "openai", "OpenAI")
        updated = AddImportsVisitor(ctx).transform_module(updated)

    if rewriter.needs_stripe_client_import:
        ctx = CodemodContext()
        AddImportsVisitor.add_needed_import(ctx, "stripe", "StripeClient")
        updated = AddImportsVisitor(ctx).transform_module(updated)

    # Clean up unused legacy openai / stripe imports safely whenever rewrites occurred
    rm_ctx = CodemodContext()
    removed_any = False
    for local_name, canonical in aliases.items():
        if canonical in {"openai", "stripe"} and not _module_uses_name(updated, local_name):
            RemoveImportsVisitor.remove_unused_import(
                rm_ctx, canonical, None, None if local_name == canonical else local_name
            )
            removed_any = True
        elif (
            canonical.startswith(("openai.", "stripe."))
            and canonical
            not in {
                "openai.OpenAI",
                "openai.AsyncOpenAI",
                "stripe.StripeClient",
            }
            and not _module_uses_name(updated, local_name)
        ):
            pkg, obj_name = canonical.split(".", 1)
            RemoveImportsVisitor.remove_unused_import(
                rm_ctx,
                pkg,
                obj_name,
                None if local_name == obj_name else local_name,
            )
            removed_any = True
    if removed_any:
        updated = RemoveImportsVisitor(rm_ctx).transform_module(updated)

    if rewriter.needs_openai_client_import or rewriter.needs_stripe_client_import or removed_any:
        updated = _normalize_import_block(updated)

    return updated, True
