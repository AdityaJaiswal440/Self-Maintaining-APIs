"""LibCST transformer for RENAME_ATTR_PATH and GLOBAL_TO_CLIENT (e.g. OpenAI v0 -> v1)."""

from __future__ import annotations

import sys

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
    ) -> None:
        self.attr_rules = attr_rules
        self.global_rules = global_rules
        self.aliases = aliases
        self.client_ctors = client_ctors
        self.line_positions = line_positions
        self.target_lines = target_lines
        self.module_client_name = module_client_name
        self.class_client_stack: list[str | None] = []
        self.changed = False
        self.inserted_client_from_global = False
        self.needs_openai_client_import = False
        self.needs_stripe_client_import = False
        self.needs_module_client_decl = False
        self.module_client_vendor: str = "openai"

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

    def leave_Assign(self, original_node: cst.Assign, updated_node: cst.Assign) -> cst.Assign:
        if not self.global_rules or len(updated_node.targets) != 1:
            return updated_node
        target_dotted = _dotted(updated_node.targets[0].target)
        if not target_dotted:
            return updated_node
        resolved_target = self._resolve_alias_chain(target_dotted)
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
                new_call = cst.Call(
                    func=cst.Name(ctor_name),
                    args=[
                        cst.Arg(
                            keyword=cst.Name("api_key"),
                            value=updated_node.value,
                            equal=cst.AssignEqual(
                                whitespace_before=cst.SimpleWhitespace(""),
                                whitespace_after=cst.SimpleWhitespace(""),
                            ),
                        )
                    ],
                )
                return updated_node.with_changes(
                    targets=[cst.AssignTarget(target=cst.Name(self.module_client_name))],
                    value=new_call,
                )
        return updated_node

    def _resolve_alias_chain(self, dotted: str) -> str:
        parts = dotted.split(".")
        head = self.aliases.get(parts[0])
        if head:
            return ".".join([head, *parts[1:]])
        return dotted

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        call_line = self.line_positions.get(original_node)
        if self.target_lines is not None and call_line not in self.target_lines:
            return updated_node
        # Skip *args / **kwargs calls (Tier-B responsibility)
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
                    if client_expr == self.module_client_name and not self.inserted_client_from_global:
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
    module: cst.Module, client_name: str, ctor_expr: str = "OpenAI()"
) -> cst.Module:
    body = list(module.body)
    last_import_idx = -1
    for idx, stmt in enumerate(body):
        if _is_import_stmt(stmt):
            last_import_idx = idx
    decl = cst.parse_statement(f"{client_name} = {ctor_expr}\n")
    decl = decl.with_changes(leading_lines=[cst.EmptyLine()])
    insert_at = last_import_idx + 1
    body.insert(insert_at, decl)
    return module.with_changes(body=tuple(body))


def apply_client_and_attr_rules(
    module: cst.Module,
    *,
    attr_rules: list[CodemodRule],
    global_rules: list[CodemodRule],
    line_positions: dict[cst.CSTNode, int],
    target_lines: set[int] | None,
) -> tuple[cst.Module, bool]:
    """Apply RENAME_ATTR_PATH and GLOBAL_TO_CLIENT transforms losslessly."""
    aliases, client_ctors = _extract_module_aliases(module)
    existing_client = _find_existing_module_client(module, aliases)
    if existing_client and global_rules:
        return module, False
    client_name = existing_client or "client"

    rewriter = _ClientAttrRewriter(
        attr_rules=attr_rules,
        global_rules=global_rules,
        aliases=aliases,
        client_ctors=client_ctors,
        line_positions=line_positions,
        target_lines=target_lines,
        module_client_name=client_name,
    )
    updated = module.visit(rewriter)
    if not rewriter.changed:
        return module, False

    if rewriter.needs_module_client_decl and existing_client is None:
        ctor_expr = (
            'StripeClient(api_key=os.environ.get("STRIPE_API_KEY", ""))'
            if rewriter.module_client_vendor == "stripe"
            else "OpenAI()"
        )
        updated = _insert_client_after_imports(updated, client_name, ctor_expr=ctor_expr)

    if rewriter.needs_openai_client_import:
        ctx = CodemodContext()
        AddImportsVisitor.add_needed_import(ctx, "openai", "OpenAI")
        updated = AddImportsVisitor(ctx).transform_module(updated)

    if rewriter.needs_stripe_client_import:
        ctx = CodemodContext()
        if rewriter.needs_module_client_decl and existing_client is None:
            AddImportsVisitor.add_needed_import(ctx, "os")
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
        elif canonical.startswith(("openai.", "stripe.")) and canonical not in {
            "openai.OpenAI",
            "openai.AsyncOpenAI",
            "stripe.StripeClient",
        } and not _module_uses_name(updated, local_name):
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
