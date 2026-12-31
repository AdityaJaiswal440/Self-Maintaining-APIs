"""Context-aware Python discovery engine (aliases, clients, wrappers, raw HTTP, dynamic kwargs)."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_python as tspython
from tree_sitter import Language, Parser

from patchwright.discovery.adapter import (
    DiscoveryReport,
    GlobalConfigSite,
    WrapperDefinition,
)
from patchwright.schemas import (
    AuthorizedSpan,
    CallSiteEvidence,
    ChangeSpec,
    CodemodRule,
    PatchRole,
    RuleKind,
    Span,
    compute_call_id,
)
from patchwright.scoping.pins import compare_api_version_pin
from patchwright.scoping.versions import iter_repo_files

_TS_PY_LANGUAGE = Language(tspython.language())

_RAW_HTTP_LIBRARIES = frozenset({"requests", "httpx", "aiohttp", "urllib"})
_RAW_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "request", "urlopen", "Request"})
_VENDOR_HOSTS: dict[str, str] = {
    "api.stripe.com": "stripe",
    "api.openai.com": "openai",
}
_GLOBAL_CONFIG_ATTRS = frozenset({"api_key", "api_base", "base_url", "organization", "api_type"})

_CLIENT_TYPES: dict[str, str] = {
    "openai.OpenAI": "openai.OpenAI",
    "openai.AsyncOpenAI": "openai.AsyncOpenAI",
    "stripe.StripeClient": "stripe.StripeClient",
}


@dataclass
class _ModuleInfo:
    rel_path: str
    module_name: str
    tree: ast.Module
    lines: list[str]
    aliases: dict[str, str]
    has_star_import: bool
    star_vendors: set[str] = field(default_factory=set)
    var_types: dict[str, str] = field(default_factory=dict)
    self_attrs: dict[str, str] = field(default_factory=dict)
    function_returns: dict[str, str] = field(default_factory=dict)
    assignments: dict[str, list[tuple[int, ast.expr]]] = field(default_factory=dict)


@dataclass
class _FuncNode:
    qualname: str
    rel_path: str
    start_line: int
    end_line: int
    node: ast.FunctionDef | ast.AsyncFunctionDef
    forwards_kwargs: bool
    calls_internal: set[str] = field(default_factory=set)
    matched_rule_sites: list[str] = field(default_factory=list)


def _file_module_name(rel_path: str) -> str:
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_imports(tree: ast.Module) -> tuple[dict[str, str], bool, set[str]]:
    aliases: dict[str, str] = {}
    star = False
    star_vendors: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                asname = alias.asname or alias.name.split(".")[0]
                aliases[asname] = alias.name if alias.asname else alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    top = node.module.split(".")[0]
                    if top in {"openai", "stripe"}:
                        star = True
                        star_vendors.add(top)
                    continue
                asname = alias.asname or alias.name
                aliases[asname] = f"{node.module}.{alias.name}"
    return aliases, star, star_vendors


def _resolve_dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        parent = _resolve_dotted(node.value, aliases)
        if parent:
            return f"{parent}.{node.attr}"
    return None


def _resolve_symbol_with_clients(
    node: ast.AST,
    mod: _ModuleInfo,
    local_types: dict[str, str],
) -> str | None:
    if isinstance(node, ast.Name):
        if node.id in local_types:
            return local_types[node.id]
        if node.id in mod.var_types:
            return mod.var_types[node.id]
        if node.id in mod.aliases:
            return mod.aliases[node.id]
        if len(mod.star_vendors) == 1:
            vendor = next(iter(mod.star_vendors))
            return f"{vendor}.{node.id}"
        return None
    if isinstance(node, ast.Attribute):
        # self.client -> tracked client type
        if (
            isinstance(node.value, ast.Name)
            and node.value.id == "self"
            and node.attr in mod.self_attrs
        ):
            return mod.self_attrs[node.attr]
        # client_factory().chat.completions.create
        if isinstance(node.value, ast.Call):
            callee = _resolve_symbol_with_clients(node.value.func, mod, local_types)
            if callee and callee in _CLIENT_TYPES:
                return f"{_CLIENT_TYPES[callee]}.{node.attr}"
            if callee and callee in mod.function_returns:
                return f"{mod.function_returns[callee]}.{node.attr}"
        parent = _resolve_symbol_with_clients(node.value, mod, local_types)
        if parent:
            return f"{parent}.{node.attr}"
    return None


def _annotation_name(ann: ast.AST | None, aliases: dict[str, str]) -> str | None:
    if ann is None:
        return None
    resolved = _resolve_dotted(ann, aliases)
    if resolved and resolved in _CLIENT_TYPES:
        return _CLIENT_TYPES[resolved]
    return None


def _collect_module_context(rel_path: str, source: str, tree: ast.Module) -> _ModuleInfo:
    aliases, star, star_vendors = _extract_imports(tree)
    mod = _ModuleInfo(
        rel_path=rel_path,
        module_name=_file_module_name(rel_path),
        tree=tree,
        lines=source.splitlines(),
        aliases=aliases,
        has_star_import=star,
        star_vendors=star_vendors,
    )

    # Pass 1: identify factory functions returning OpenAI() / StripeClient()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Call):
                    callee = _resolve_dotted(sub.value.func, aliases)
                    if callee in _CLIENT_TYPES:
                        mod.function_returns[node.name] = _CLIENT_TYPES[callee]
                        break

    # Pass 2: track module vars, self.client attrs, and assignment map for kwarg/url tracing
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    mod.assignments.setdefault(target.id, []).append((node.lineno, node.value))
                    if isinstance(node.value, ast.Call):
                        callee = _resolve_dotted(node.value.func, aliases)
                        if callee in _CLIENT_TYPES:
                            mod.var_types[target.id] = _CLIENT_TYPES[callee]
                        elif callee and callee in mod.function_returns:
                            mod.var_types[target.id] = mod.function_returns[callee]
                elif (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    and isinstance(node.value, ast.Call)
                ):
                    callee = _resolve_dotted(node.value.func, aliases)
                    if callee in _CLIENT_TYPES:
                        mod.self_attrs[target.attr] = _CLIENT_TYPES[callee]
                    elif callee and callee in mod.function_returns:
                        mod.self_attrs[target.attr] = mod.function_returns[callee]
        elif isinstance(node, ast.AnnAssign):
            ann_type = _annotation_name(node.annotation, aliases)
            if isinstance(node.target, ast.Name):
                if node.value is not None:
                    mod.assignments.setdefault(node.target.id, []).append((node.lineno, node.value))
                if ann_type:
                    mod.var_types[node.target.id] = ann_type
                elif node.value is not None and isinstance(node.value, ast.Call):
                    callee = _resolve_dotted(node.value.func, aliases)
                    if callee in _CLIENT_TYPES:
                        mod.var_types[node.target.id] = _CLIENT_TYPES[callee]
            elif (
                isinstance(node.target, ast.Attribute)
                and isinstance(node.target.value, ast.Name)
                and node.target.value.id == "self"
                and ann_type
            ):
                mod.self_attrs[node.target.attr] = ann_type

    return mod


def _enclosing_try_pass(parents: dict[int, ast.AST], node: ast.AST) -> bool:
    """Return True if node sits inside a `try: ... except Exception: pass` block."""
    cur: ast.AST | None = node
    while cur is not None:
        parent = parents.get(id(cur))
        if isinstance(parent, ast.Try):
            for handler in parent.handlers:
                if len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass):
                    return True
        cur = parent
    return False


def _build_parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _extract_dict_keys(
    expr: ast.AST,
    assignments: dict[str, list[tuple[int, ast.expr]]],
    before_line: int,
    *,
    depth: int = 0,
    max_depth: int = 3,
    visited: frozenset[str] = frozenset(),
    spans_out: list[tuple[int, int]],
) -> tuple[list[str], bool]:
    """
    Bounded <=3-hop tracing of dict literals / dict(...) / {**a, 'k': v}.
    Returns (resolved_keys, fully_resolved).
    """
    if isinstance(expr, ast.Dict):
        keys: list[str] = []
        resolved = True
        for k, v in zip(expr.keys, expr.values, strict=False):
            if k is None:
                # Dict unpacking {**other} does not consume a variable assignment hop itself
                sub_keys, sub_ok = _extract_dict_keys(
                    v,
                    assignments,
                    before_line,
                    depth=depth,
                    max_depth=max_depth,
                    visited=visited,
                    spans_out=spans_out,
                )
                keys.extend(sub_keys)
                resolved = resolved and sub_ok
            elif isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.append(k.value)
            else:
                resolved = False
        return keys, resolved

    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict":
        keys = [kw.arg for kw in expr.keywords if kw.arg]
        if any(kw.arg is None for kw in expr.keywords) or expr.args:
            return keys, False
        return keys, True

    if isinstance(expr, ast.Name) and depth < max_depth and expr.id not in visited:
        candidates = [(ln, val) for ln, val in assignments.get(expr.id, []) if ln <= before_line]
        if not candidates:
            return [], False
        ln, val_expr = candidates[-1]
        end_ln = getattr(val_expr, "end_lineno", ln) or ln
        spans_out.append((ln, end_ln))
        return _extract_dict_keys(
            val_expr,
            assignments,
            ln,
            depth=depth + 1,
            max_depth=max_depth,
            visited=visited | {expr.id},
            spans_out=spans_out,
        )

    return [], False


def _extract_url_vendor(expr: ast.AST, mod: _ModuleInfo, before_line: int) -> str | None:
    text: str | None = None
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        text = expr.value
    elif isinstance(expr, ast.JoinedStr):
        parts = [v.value for v in expr.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        text = "".join(parts)
    elif isinstance(expr, ast.Name):
        cands = [(ln, val) for ln, val in mod.assignments.get(expr.id, []) if ln <= before_line]
        if cands:
            return _extract_url_vendor(cands[-1][1], mod, cands[-1][0])

    if not text:
        return None
    for host, vendor in _VENDOR_HOSTS.items():
        if host in text:
            return vendor
    return None


def _compute_confidence(
    *,
    has_star_import: bool,
    wrapper_hops: int,
    raw_http: bool,
    is_dynamic_kwargs: bool,
    dynamic_trace_resolved: bool,
    swallowed_try: bool,
    ambiguous_wrapper: bool = False,
) -> float:
    score = 1.0
    if has_star_import:
        score -= 0.3
    score -= 0.1 * wrapper_hops
    if raw_http:
        score -= 0.4
    if swallowed_try:
        score -= 0.05
    if is_dynamic_kwargs and not dynamic_trace_resolved:
        score *= 0.5
    return round(max(0.0, min(1.0, score)), 4)


def _pin_value_is_affected(pin_value: str, spec: ChangeSpec, rule: CodemodRule) -> bool:
    if spec.pinned_api_versions:
        for pin in spec.pinned_api_versions:
            if (
                pin.header.lower() == rule.match_symbol.lower()
                or rule.match_symbol in {"stripe.api_version", "stripe_version"}
                or len(spec.pinned_api_versions) == 1
            ):
                cmp_res = compare_api_version_pin(pin_value, pin.affected_if)
                if cmp_res is not None:
                    return cmp_res
                return True
    return rule.new_symbol is not None and pin_value != rule.new_symbol


def _rule_matches_call(
    rule: CodemodRule,
    symbol_path: str,
    node: ast.Call,
    kwargs_literal: list[str],
    kwargs_dynamic_names: list[str],
    is_dynamic_kwargs: bool,
    dynamic_trace_resolved: bool,
    spec: ChangeSpec | None = None,
) -> bool:
    if rule.kind == RuleKind.REPLACE_API_VERSION_PIN:
        if symbol_path == rule.match_symbol or symbol_path.startswith("stripe."):
            for kw in node.keywords:
                if kw.arg in {"stripe_version", rule.match_symbol}:
                    if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        if spec is not None:
                            return _pin_value_is_affected(kw.value.value, spec, rule)
                        return rule.new_symbol is not None and kw.value.value != rule.new_symbol
                    return True
        return False

    if symbol_path != rule.match_symbol:
        return False

    if rule.kind == RuleKind.RENAME_KWARG:
        target_keys = set(rule.kwarg_map.keys()) | set(rule.drop_kwargs)
        if not target_keys:
            return True
        if target_keys & set(kwargs_literal):
            return True
        if target_keys & set(kwargs_dynamic_names):
            return True
        return is_dynamic_kwargs and not dynamic_trace_resolved

    if rule.kind == RuleKind.REPLACE_LITERAL:
        retired = set(rule.kwarg_map.keys())
        for kw in node.keywords:
            if kw.arg == "model":
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    return kw.value.value in retired
                # Untraceable dynamic model= argument (O10) -> flag so blast radius routes to Guided Issue
                return True
        return False

    return True


def _build_call_graph(modules: dict[str, _ModuleInfo]) -> dict[str, _FuncNode]:
    """Collect package-local functions/methods and direct intra-project calls."""
    funcs: dict[str, _FuncNode] = {}
    simple_index: dict[str, list[str]] = {}

    for mod in modules.values():
        for node in mod.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qn = f"{mod.module_name}.{node.name}" if mod.module_name else node.name
                has_kw = node.args.kwarg is not None or len(node.args.args) > 0
                fn = _FuncNode(
                    qualname=qn,
                    rel_path=mod.rel_path,
                    start_line=node.lineno,
                    end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                    node=node,
                    forwards_kwargs=has_kw,
                )
                funcs[qn] = fn
                simple_index.setdefault(node.name, []).append(qn)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        prefix = f"{mod.module_name}.{node.name}" if mod.module_name else node.name
                        qn = f"{prefix}.{item.name}"
                        has_kw = item.args.kwarg is not None or len(item.args.args) > 1
                        fn = _FuncNode(
                            qualname=qn,
                            rel_path=mod.rel_path,
                            start_line=item.lineno,
                            end_line=getattr(item, "end_lineno", item.lineno) or item.lineno,
                            node=item,
                            forwards_kwargs=has_kw,
                        )
                        funcs[qn] = fn
                        simple_index.setdefault(f"{node.name}.{item.name}", []).append(qn)
                        simple_index.setdefault(item.name, []).append(qn)

    for qn, fn in funcs.items():
        mod = modules[fn.rel_path]
        for sub in ast.walk(fn.node):
            if not isinstance(sub, ast.Call):
                continue
            target_name = _resolve_dotted(sub.func, mod.aliases)
            if not target_name:
                continue
            if target_name in funcs and target_name != qn:
                fn.calls_internal.add(target_name)
            else:
                # Match unqualified same-module / class method call
                cand = (
                    f"{mod.module_name}.{target_name}"
                    if mod.module_name and not target_name.startswith(mod.module_name)
                    else target_name
                )
                if cand in funcs and cand != qn:
                    fn.calls_internal.add(cand)
                elif isinstance(sub.func, ast.Attribute) and sub.func.attr in simple_index:
                    for target_qn in simple_index[sub.func.attr]:
                        if target_qn != qn:
                            fn.calls_internal.add(target_qn)
    return funcs


class PythonAdapter:
    """v1 Python codebase discovery adapter using stdlib ast + tree-sitter-python."""

    def __init__(self) -> None:
        self._ts_parser = Parser(_TS_PY_LANGUAGE)

    def discover(self, repo_root: Path, specs: list[ChangeSpec]) -> DiscoveryReport:
        root = repo_root.resolve()
        py_files = iter_repo_files(root, suffix=".py")

        modules: dict[str, _ModuleInfo] = {}
        unparseable: list[dict[str, str]] = []
        ambiguous: list[str] = []

        for fpath in py_files:
            rel = fpath.relative_to(root).as_posix()
            try:
                raw_bytes = fpath.read_bytes()
                source = raw_bytes.decode("utf-8")
                # Parse with tree-sitter for span/error-tolerant sanity, then stdlib ast
                self._ts_parser.parse(raw_bytes)
                tree = ast.parse(source)
            except (OSError, UnicodeDecodeError, SyntaxError) as exc:
                unparseable.append({"file": rel, "error": str(exc)})
                continue

            mod = _collect_module_context(rel, source, tree)
            modules[rel] = mod
            if mod.has_star_import:
                ambiguous.append(rel)

        # Build package-local wrapper call graph
        func_graph = _build_call_graph(modules)
        reverse_callers: dict[str, set[str]] = {}
        for caller_qn, fn in func_graph.items():
            for callee_qn in fn.calls_internal:
                reverse_callers.setdefault(callee_qn, set()).add(caller_qn)

        all_rules: list[tuple[ChangeSpec, CodemodRule]] = [
            (spec, rule) for spec in specs for rule in spec.deterministic_codemod_rule
        ]
        target_vendors = {spec.vendor.value for spec in specs}

        global_configs: list[GlobalConfigSite] = []
        raw_evidences: list[CallSiteEvidence] = []
        wrapper_defs: dict[str, WrapperDefinition] = {}
        dynamic_origins: dict[str, list[AuthorizedSpan]] = {}

        for mod in modules.values():
            parents = _build_parent_map(mod.tree)
            local_func_map = self._map_lines_to_funcs(mod.rel_path, func_graph.values())
            self._scan_module_sites(
                mod=mod,
                parents=parents,
                local_func_map=local_func_map,
                func_graph=func_graph,
                reverse_callers=reverse_callers,
                all_rules=all_rules,
                target_vendors=target_vendors,
                global_configs=global_configs,
                evidences=raw_evidences,
                wrapper_defs=wrapper_defs,
                dynamic_origins=dynamic_origins,
            )

        raw_evidences.sort(key=lambda e: (e.span.file, e.span.start_line, e.span.start_col))
        return DiscoveryReport(
            call_sites=raw_evidences,
            unparseable_files=unparseable,
            global_sdk_configs=global_configs,
            wrapper_definitions=wrapper_defs,
            dynamic_origin_spans=dynamic_origins,
            ambiguous_files=sorted(set(ambiguous)),
        )

    @staticmethod
    def _map_lines_to_funcs(
        rel_path: str, funcs: Iterable[_FuncNode]
    ) -> list[_FuncNode]:
        return sorted(
            (f for f in funcs if f.rel_path == rel_path),
            key=lambda f: (f.start_line, -(f.end_line - f.start_line)),
        )

    @staticmethod
    def _enclosing_func(line: int, funcs: list[_FuncNode]) -> _FuncNode | None:
        best: _FuncNode | None = None
        for fn in funcs:
            if (
                fn.start_line <= line <= fn.end_line
                and (
                    best is None
                    or (fn.end_line - fn.start_line) <= (best.end_line - best.start_line)
                )
            ):
                best = fn
        return best

    def _scan_module_sites(
        self,
        *,
        mod: _ModuleInfo,
        parents: dict[int, ast.AST],
        local_func_map: list[_FuncNode],
        func_graph: dict[str, _FuncNode],
        reverse_callers: dict[str, set[str]],
        all_rules: list[tuple[ChangeSpec, CodemodRule]],
        target_vendors: set[str],
        global_configs: list[GlobalConfigSite],
        evidences: list[CallSiteEvidence],
        wrapper_defs: dict[str, WrapperDefinition],
        dynamic_origins: dict[str, list[AuthorizedSpan]],
    ) -> None:
        # Track function-local client assignments scoped per enclosing function
        func_local_types: dict[str, dict[str, str]] = {}
        for fn in local_func_map:
            ftypes: dict[str, str] = {}
            for sub in ast.walk(fn.node):
                if isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        if isinstance(t, ast.Name) and isinstance(sub.value, ast.Call):
                            callee = _resolve_dotted(sub.value.func, mod.aliases)
                            if callee in _CLIENT_TYPES:
                                ftypes[t.id] = _CLIENT_TYPES[callee]
                            elif callee and callee in mod.function_returns:
                                ftypes[t.id] = mod.function_returns[callee]
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name):
                    ann = _annotation_name(sub.annotation, mod.aliases)
                    if ann:
                        ftypes[sub.target.id] = ann
            func_local_types[fn.qualname] = ftypes

        def _local_types_at(line: int) -> dict[str, str]:
            enc = self._enclosing_func(line, local_func_map)
            return func_local_types.get(enc.qualname, {}) if enc else {}

        def _wrapper_chain_for(line: int) -> tuple[list[str], bool]:
            enclosing = self._enclosing_func(line, local_func_map)
            if enclosing is None:
                return [], False
            chain: list[str] = []
            # Walk up <= 2 caller hops
            hop1_callers = sorted(reverse_callers.get(enclosing.qualname, set()))
            if hop1_callers and enclosing.forwards_kwargs:
                chain.append(enclosing.qualname)
                wrapper_defs[enclosing.qualname] = WrapperDefinition(
                    qualname=enclosing.qualname,
                    file=enclosing.rel_path,
                    start_line=enclosing.start_line,
                    end_line=enclosing.end_line,
                    forwards_kwargs=enclosing.forwards_kwargs,
                )
                hop2 = [c for c in hop1_callers if c in func_graph and func_graph[c].forwards_kwargs]
                if hop2:
                    first = func_graph[hop2[0]]
                    chain.append(first.qualname)
                    wrapper_defs[first.qualname] = WrapperDefinition(
                        qualname=first.qualname,
                        file=first.rel_path,
                        start_line=first.start_line,
                        end_line=first.end_line,
                        forwards_kwargs=first.forwards_kwargs,
                    )
                    if len(hop2) > 1:
                        return chain, True
            return chain, False

        for node in ast.walk(mod.tree):
            # 1. Global SDK config mutations + GLOBAL_TO_CLIENT + REPLACE_API_VERSION_PIN
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Attribute):
                        sym = _resolve_dotted(target, mod.aliases)
                        if not sym:
                            continue
                        parts = sym.split(".")
                        if (
                            len(parts) == 2
                            and parts[0] in {"openai", "stripe"}
                            and parts[1] in _GLOBAL_CONFIG_ATTRS
                        ):
                            global_configs.append(
                                GlobalConfigSite(
                                    file=mod.rel_path,
                                    line=node.lineno,
                                    sdk=parts[0],
                                    attr=parts[1],
                                    symbol=sym,
                                )
                            )
                            matched_rules = [
                                rule.rule_id
                                for _sp, rule in all_rules
                                if rule.kind == RuleKind.GLOBAL_TO_CLIENT and rule.match_symbol == sym
                            ]
                            if matched_rules:
                                span = Span(
                                    file=mod.rel_path,
                                    start_line=node.lineno,
                                    start_col=node.col_offset,
                                    end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                                    end_col=getattr(node, "end_col_offset", node.col_offset)
                                    or node.col_offset,
                                )
                                evidences.append(
                                    CallSiteEvidence(
                                        call_id=compute_call_id(
                                            mod.rel_path, node.lineno, node.col_offset, sym
                                        ),
                                        span=span,
                                        symbol_path=sym,
                                        raw_symbol_text=ast.unparse(target),
                                        confidence=1.0 if not mod.has_star_import else 0.7,
                                        rule_ids=matched_rules,
                                    )
                                )
                        pin_rules = [
                            rule.rule_id
                            for sp, rule in all_rules
                            if rule.kind == RuleKind.REPLACE_API_VERSION_PIN
                            and rule.match_symbol == sym
                            and (
                                not (
                                    isinstance(node.value, ast.Constant)
                                    and isinstance(node.value.value, str)
                                )
                                or _pin_value_is_affected(node.value.value, sp, rule)
                            )
                        ]
                        if pin_rules:
                            span = Span(
                                file=mod.rel_path,
                                start_line=node.lineno,
                                start_col=node.col_offset,
                                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                                end_col=getattr(node, "end_col_offset", node.col_offset)
                                or node.col_offset,
                            )
                            evidences.append(
                                CallSiteEvidence(
                                    call_id=compute_call_id(
                                        mod.rel_path, node.lineno, node.col_offset, sym
                                    ),
                                    span=span,
                                    symbol_path=sym,
                                    raw_symbol_text=ast.unparse(target),
                                    confidence=(
                                        1.0
                                        if isinstance(node.value, ast.Constant)
                                        and isinstance(node.value.value, str)
                                        else 0.5
                                    ),
                                    rule_ids=pin_rules,
                                )
                            )

            elif isinstance(node, ast.Dict):
                for key_node, val_node in zip(node.keys, node.values, strict=False):
                    if not (
                        isinstance(key_node, ast.Constant)
                        and isinstance(key_node.value, str)
                        and isinstance(val_node, ast.Constant)
                        and isinstance(val_node.value, str)
                    ):
                        continue
                    key_str = key_node.value
                    val_str = val_node.value
                    pin_rules = [
                        rule.rule_id
                        for sp, rule in all_rules
                        if rule.kind == RuleKind.REPLACE_API_VERSION_PIN
                        and rule.match_symbol.lower() == key_str.lower()
                        and _pin_value_is_affected(val_str, sp, rule)
                    ]
                    if pin_rules:
                        span = Span(
                            file=mod.rel_path,
                            start_line=key_node.lineno,
                            start_col=key_node.col_offset,
                            end_line=getattr(val_node, "end_lineno", val_node.lineno)
                            or val_node.lineno,
                            end_col=getattr(val_node, "end_col_offset", val_node.col_offset)
                            or val_node.col_offset,
                        )
                        evidences.append(
                            CallSiteEvidence(
                                call_id=compute_call_id(
                                    mod.rel_path,
                                    key_node.lineno,
                                    key_node.col_offset,
                                    key_str,
                                ),
                                span=span,
                                symbol_path=key_str,
                                raw_symbol_text=f"{key_str}={val_str}",
                                confidence=1.0 if not mod.has_star_import else 0.7,
                                rule_ids=pin_rules,
                            )
                        )

            # 2. Import renames (RENAME_IMPORT)
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    full_sym = f"{node.module}.{alias.name}"
                    matched_rules = [
                        rule.rule_id
                        for _sp, rule in all_rules
                        if rule.kind == RuleKind.RENAME_IMPORT and rule.match_symbol == full_sym
                    ]
                    if matched_rules:
                        span = Span(
                            file=mod.rel_path,
                            start_line=node.lineno,
                            start_col=node.col_offset,
                            end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                            end_col=getattr(node, "end_col_offset", node.col_offset)
                            or node.col_offset,
                        )
                        evidences.append(
                            CallSiteEvidence(
                                call_id=compute_call_id(
                                    mod.rel_path, node.lineno, node.col_offset, full_sym
                                ),
                                span=span,
                                symbol_path=full_sym,
                                raw_symbol_text=f"from {node.module} import {alias.name}",
                                confidence=1.0,
                                rule_ids=matched_rules,
                            )
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    matched_rules = [
                        rule.rule_id
                        for _sp, rule in all_rules
                        if rule.kind == RuleKind.RENAME_IMPORT
                        and (
                            alias.name == rule.match_symbol
                            or (
                                "." in rule.match_symbol
                                and alias.name == rule.match_symbol.rsplit(".", 1)[0]
                            )
                        )
                    ]
                    if matched_rules:
                        span = Span(
                            file=mod.rel_path,
                            start_line=node.lineno,
                            start_col=node.col_offset,
                            end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                            end_col=getattr(node, "end_col_offset", node.col_offset)
                            or node.col_offset,
                        )
                        evidences.append(
                            CallSiteEvidence(
                                call_id=compute_call_id(
                                    mod.rel_path, node.lineno, node.col_offset, alias.name
                                ),
                                span=span,
                                symbol_path=alias.name,
                                raw_symbol_text=f"import {alias.name}",
                                confidence=1.0,
                                rule_ids=matched_rules,
                            )
                        )

            # 3. Attribute accesses matching RENAME_IMPORT outside calls (e.g., except openai.error.RateLimitError:)
            elif isinstance(node, ast.Attribute) and not isinstance(parents.get(id(node)), ast.Call):
                sym = _resolve_dotted(node, mod.aliases)
                if sym:
                    matched_rules = [
                        rule.rule_id
                        for _sp, rule in all_rules
                        if rule.kind == RuleKind.RENAME_IMPORT and rule.match_symbol == sym
                    ]
                    if matched_rules:
                        span = Span(
                            file=mod.rel_path,
                            start_line=node.lineno,
                            start_col=node.col_offset,
                            end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                            end_col=getattr(node, "end_col_offset", node.col_offset)
                            or node.col_offset,
                        )
                        evidences.append(
                            CallSiteEvidence(
                                call_id=compute_call_id(
                                    mod.rel_path, node.lineno, node.col_offset, sym
                                ),
                                span=span,
                                symbol_path=sym,
                                raw_symbol_text=ast.unparse(node),
                                confidence=1.0,
                                rule_ids=matched_rules,
                            )
                        )

            # 4. Call sites (SDK methods + raw HTTP)
            elif isinstance(node, ast.Call):
                symbol_path = _resolve_symbol_with_clients(
                    node.func, mod, _local_types_at(node.lineno)
                )
                raw_symbol = ast.unparse(node.func)
                kwargs_literal = [kw.arg for kw in node.keywords if kw.arg is not None]
                star_kws = [kw.value for kw in node.keywords if kw.arg is None]
                is_dynamic = len(star_kws) > 0
                dyn_names: list[str] = []
                dyn_resolved = True
                origin_line_ranges: list[tuple[int, int]] = []

                if is_dynamic:
                    enc_fn = self._enclosing_func(node.lineno, local_func_map)
                    enc_kw_name = (
                        enc_fn.node.args.kwarg.arg
                        if enc_fn and enc_fn.node.args.kwarg
                        else None
                    )
                    for star_val in star_kws:
                        keys, ok = _extract_dict_keys(
                            star_val,
                            mod.assignments,
                            node.lineno,
                            spans_out=origin_line_ranges,
                        )
                        if (
                            not ok
                            and isinstance(star_val, ast.Name)
                            and enc_fn is not None
                            and enc_kw_name == star_val.id
                        ):
                            target_fn_name = enc_fn.node.name
                            caller_keys: list[str] = []
                            caller_ok = True
                            found_caller = False
                            for sub in ast.walk(mod.tree):
                                if not isinstance(sub, ast.Call):
                                    continue
                                callee_match = (
                                    isinstance(sub.func, ast.Name)
                                    and sub.func.id == target_fn_name
                                ) or (
                                    isinstance(sub.func, ast.Attribute)
                                    and sub.func.attr == target_fn_name
                                )
                                if not callee_match:
                                    continue
                                found_caller = True
                                for ckw in sub.keywords:
                                    if ckw.arg is not None:
                                        caller_keys.append(ckw.arg)
                                    else:
                                        sk, sok = _extract_dict_keys(
                                            ckw.value,
                                            mod.assignments,
                                            sub.lineno,
                                            spans_out=origin_line_ranges,
                                        )
                                        caller_keys.extend(sk)
                                        caller_ok = caller_ok and sok
                            if found_caller and caller_keys:
                                keys = caller_keys
                                ok = caller_ok
                        dyn_names.extend(keys)
                        dyn_resolved = dyn_resolved and ok

                # Check raw HTTP calls first
                dotted = _resolve_dotted(node.func, mod.aliases) or ""
                top_pkg = dotted.split(".")[0]
                method_attr = dotted.split(".")[-1] if dotted else ""
                is_raw_http = top_pkg in _RAW_HTTP_LIBRARIES and method_attr in _RAW_HTTP_METHODS
                if is_raw_http:
                    url_expr: ast.AST | None = node.args[0] if node.args else None
                    if url_expr is None:
                        url_expr = next((kw.value for kw in node.keywords if kw.arg == "url"), None)
                    vendor = _extract_url_vendor(url_expr, mod, node.lineno) if url_expr else None
                    if vendor and vendor in target_vendors:
                        chain, amb_wrap = _wrapper_chain_for(node.lineno)
                        swallowed = _enclosing_try_pass(parents, node)
                        conf = _compute_confidence(
                            has_star_import=mod.has_star_import,
                            wrapper_hops=len(chain),
                            raw_http=True,
                            is_dynamic_kwargs=is_dynamic,
                            dynamic_trace_resolved=dyn_resolved,
                            swallowed_try=swallowed,
                            ambiguous_wrapper=amb_wrap,
                        )
                        cid = compute_call_id(mod.rel_path, node.lineno, node.col_offset, dotted)
                        span = Span(
                            file=mod.rel_path,
                            start_line=node.lineno,
                            start_col=node.col_offset,
                            end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                            end_col=getattr(node, "end_col_offset", node.col_offset)
                            or node.col_offset,
                        )
                        evidences.append(
                            CallSiteEvidence(
                                call_id=cid,
                                span=span,
                                symbol_path=f"raw_http.{vendor}.{dotted}",
                                raw_symbol_text=raw_symbol,
                                wrapper_chain=chain,
                                is_dynamic_kwargs=is_dynamic,
                                dynamic_trace_resolved=dyn_resolved,
                                raw_http=True,
                                kwargs_literal=kwargs_literal,
                                kwargs_dynamic_names=dyn_names,
                                confidence=conf,
                                rule_ids=[
                                    r.rule_id for sp, r in all_rules if sp.vendor.value == vendor
                                ],
                            )
                        )
                    continue

                if not symbol_path:
                    continue

                matched = [
                    rule.rule_id
                    for sp, rule in all_rules
                    if _rule_matches_call(
                        rule,
                        symbol_path,
                        node,
                        kwargs_literal,
                        dyn_names,
                        is_dynamic,
                        dyn_resolved,
                        spec=sp,
                    )
                ]
                if not matched:
                    continue

                chain, amb_wrap = _wrapper_chain_for(node.lineno)
                swallowed = _enclosing_try_pass(parents, node)
                conf = _compute_confidence(
                    has_star_import=mod.has_star_import,
                    wrapper_hops=len(chain),
                    raw_http=False,
                    is_dynamic_kwargs=is_dynamic,
                    dynamic_trace_resolved=dyn_resolved,
                    swallowed_try=swallowed,
                    ambiguous_wrapper=amb_wrap,
                )
                # Direct instantiation of a renamed import (e.g., openai.error.RateLimitError(...))
                # cannot be safely auto-migrated because openai>=1.0 HTTP status error constructors
                # require keyword-only `response` and `body` arguments.
                calls_renamed_import = any(
                    rule.kind == RuleKind.RENAME_IMPORT
                    and rule.rule_id in matched
                    for _sp, rule in all_rules
                )
                if calls_renamed_import:
                    conf = min(conf, 0.45)

                cid = compute_call_id(mod.rel_path, node.lineno, node.col_offset, symbol_path)
                span = Span(
                    file=mod.rel_path,
                    start_line=node.lineno,
                    start_col=node.col_offset,
                    end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                    end_col=getattr(node, "end_col_offset", node.col_offset) or node.col_offset,
                )
                evidences.append(
                    CallSiteEvidence(
                        call_id=cid,
                        span=span,
                        symbol_path=symbol_path,
                        raw_symbol_text=raw_symbol,
                        wrapper_chain=chain,
                        is_dynamic_kwargs=is_dynamic,
                        dynamic_trace_resolved=dyn_resolved,
                        raw_http=False,
                        kwargs_literal=kwargs_literal,
                        kwargs_dynamic_names=dyn_names,
                        confidence=conf,
                        rule_ids=matched,
                    )
                )
                if origin_line_ranges:
                    dynamic_origins[cid] = [
                        AuthorizedSpan(
                            file=mod.rel_path,
                            start_line=max(1, s - 2),
                            end_line=e + 2,
                            role=PatchRole.CALL_SITE,
                            source_reason="dynamic_kwarg_origin",
                        )
                        for s, e in origin_line_ranges
                    ]
