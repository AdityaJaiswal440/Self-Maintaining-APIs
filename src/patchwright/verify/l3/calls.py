"""Match planned call sites to patched calls and describe each call for the checks (Section 6.5, L3)."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

from patchwright.patch.sync import _is_test_file
from patchwright.schemas import (
    CallSiteEvidence,
    ChangeSpec,
    CodemodRule,
    PatchPlan,
    PatchRole,
    RuleKind,
)
from patchwright.verify.l1_static import parse, python_files
from patchwright.verify.l3.arguments import dict_contents
from patchwright.verify.l3.common import _CLIENT_CTORS
from patchwright.verify.l3.scopes import FileScopes
from patchwright.verify.l3.sites import (
    LineMap,
    Occurrence,
    PlannedSite,
    build_line_map,
    match_sites,
)


def _literal_or_placeholder(expr: ast.AST) -> tuple[Any, bool]:
    """Return (python_value, is_literal)."""
    try:
        val = ast.literal_eval(expr)
        return val, True
    except (ValueError, TypeError, SyntaxError):
        return "__DYNAMIC_EXPR__", False


def _resolve_post_symbol(node: ast.Call, scopes: FileScopes) -> str | None:
    """The SDK symbol a call provably reaches in its own scope; None if that is not certain."""
    resolved = scopes.resolve(node.func)
    if resolved is None:
        return None
    if resolved.dotted in _CLIENT_CTORS:
        return None if resolved.is_instance else f"{resolved.dotted}.__init__"
    return resolved.dotted


def _ctor_symbols(new_symbol: str | None) -> set[str]:
    """`OpenAI(api_key=...)` -> {"openai.OpenAI.__init__"}."""
    name = (new_symbol or "").split("(")[0].strip()
    return {
        f"{full}.__init__" for full in _CLIENT_CTORS.values() if full.rsplit(".", 1)[-1] == name
    }


def _same_symbol(symbol: str, other: str) -> bool:
    return symbol.removesuffix(".__init__") == other.removesuffix(".__init__")


def _expected_form(site: CallSiteEvidence, spec: ChangeSpec) -> Callable[[Occurrence], bool] | None:
    """What the planned call site must look like after patching, from the rules that matched it."""
    by_id = {r.rule_id: r for r in spec.deterministic_codemod_rule}
    matched = [by_id[rule_id] for rule_id in site.rule_ids if rule_id in by_id]
    kinds = {r.kind for r in matched}

    def first(kind: RuleKind) -> CodemodRule:
        return next(r for r in matched if r.kind == kind)

    if RuleKind.GLOBAL_TO_CLIENT in kinds:
        ctors = _ctor_symbols(first(RuleKind.GLOBAL_TO_CLIENT).new_symbol)
        return (lambda occ: occ.kind == "call" and occ.symbol in ctors) if ctors else None
    if RuleKind.RENAME_IMPORT in kinds:
        new_symbol = first(RuleKind.RENAME_IMPORT).new_symbol
        return (lambda occ: occ.kind == "ref" and occ.symbol == new_symbol) if new_symbol else None
    if RuleKind.REPLACE_API_VERSION_PIN in kinds:
        rule = first(RuleKind.REPLACE_API_VERSION_PIN)
        if "=" in site.raw_symbol_text and site.symbol_path.lower() == rule.match_symbol.lower():
            return lambda occ: (
                occ.kind == "pin_dict" and occ.symbol.lower() == site.symbol_path.lower()
            )
        if site.symbol_path == rule.match_symbol:
            return lambda occ: occ.kind == "pin_assign" and occ.symbol == site.symbol_path
        return lambda occ: (
            occ.kind == "call"
            and _same_symbol(occ.symbol, site.symbol_path)
            and bool(occ.data.get("has_stripe_version"))
        )
    attr_rules = [r for r in matched if r.kind == RuleKind.RENAME_ATTR_PATH and r.new_symbol]
    new_symbol = attr_rules[0].new_symbol if attr_rules else site.symbol_path
    if not new_symbol:
        return None
    if new_symbol.startswith("client."):
        tail = new_symbol[len("client.") :]
        return lambda occ: (
            occ.kind == "call"
            and occ.symbol.endswith(f".{tail}")
            and occ.symbol.startswith(tuple(f"{c}." for c in _CLIENT_CTORS.values()))
        )
    return lambda occ: occ.kind == "call" and _same_symbol(occ.symbol, new_symbol)


def _call_data(node: ast.Call, symbol: str, scopes: FileScopes) -> dict[str, Any]:
    """Everything the L3 checks need to know about one post-patch call."""
    data: dict[str, Any] = {
        "kind": "callable",
        "symbol": symbol,
        "kwarg_names": [],
        "positional": [],
        "params_keys": None,
        "payload": {},
        "maybe_keys": [],
        "has_unresolved": any(isinstance(arg, ast.Starred) for arg in node.args),
        "is_ctor": symbol.endswith(".__init__"),
        "has_stripe_version": any(kw.arg == "stripe_version" for kw in node.keywords),
        "is_pin_ctor": False,
    }
    for arg in node.args:
        # Which parameter this is only becomes known from the signature in the target-venv.
        data["positional"].append(
            {"value": _literal_or_placeholder(arg), "dict": _dict_fields(scopes, arg)}
        )
    for kw in node.keywords:
        if kw.arg is None:
            fields = _dict_fields(scopes, kw.value)
            data["kwarg_names"] += fields["payload"]
            _add_fields(data, fields)
            continue
        data["kwarg_names"].append(kw.arg)
        if kw.arg == "params":
            _add_params(data, _dict_fields(scopes, kw.value))
        else:
            data["payload"][kw.arg] = _literal_or_placeholder(kw.value)
    return data


def _dict_fields(scopes: FileScopes, node: ast.expr) -> dict[str, Any]:
    if isinstance(node, ast.Constant) and node.value is None:
        node = ast.Dict(keys=[], values=[])  # `params=None` sends nothing
    contents = dict_contents(scopes, node)
    return {
        "payload": {key: _literal_or_placeholder(value) for key, value in contents.items.items()},
        "maybe": sorted(contents.maybe),
        "complete": contents.complete,
    }


def _add_fields(data: dict[str, Any], fields: dict[str, Any]) -> None:
    data["payload"] = {**data["payload"], **fields["payload"]}
    data["maybe_keys"] = [*data["maybe_keys"], *fields["maybe"]]
    data["has_unresolved"] = data["has_unresolved"] or not fields["complete"]


def _add_params(data: dict[str, Any], fields: dict[str, Any]) -> None:
    data["params_keys"] = sorted(fields["payload"])
    _add_fields(data, fields)


def _probe_input(probe: dict[str, Any]) -> dict[str, Any]:
    """The part of a probe that the script in the target-venv needs."""
    keys = ("call_id", "kind", "symbol", "kwarg_names", "params_keys")
    positional = [{"dict_keys": sorted(arg["dict"]["payload"])} for arg in probe["positional"]]
    return {**{key: probe[key] for key in keys}, "positional": positional}


def _name_positional_arguments(probe: dict[str, Any], names: list[str]) -> None:
    """Add positional arguments to the payload under the parameter names the SDK gives them."""
    for index, argument in enumerate(probe.get("positional", [])):
        name = names[index] if index < len(names) else ""
        if name == "params":
            _add_params(probe, argument["dict"])
        elif name:
            probe["payload"][name] = argument["value"]
        else:
            probe["has_unresolved"] = True


def _scan_occurrences(rel_file: str, scopes: FileScopes, spec: ChangeSpec) -> list[Occurrence]:
    """Every call, reference and pin in a patched file that a planned call site could map to."""
    rules = spec.deterministic_codemod_rule
    ref_symbols = {r.new_symbol for r in rules if r.kind == RuleKind.RENAME_IMPORT and r.new_symbol}
    pin_symbols = {
        r.match_symbol.lower() for r in rules if r.kind == RuleKind.REPLACE_API_VERSION_PIN
    }
    tree = scopes.tree
    found: list[Occurrence] = []

    def add(node: ast.AST, kind: str, symbol: str, data: Any) -> None:
        found.append(
            Occurrence(rel_file, node.lineno, node.col_offset, kind, symbol, data, node)  # type: ignore[attr-defined]
        )

    def ref_probe(symbol: str) -> dict[str, Any]:
        return {
            "kind": "attribute_exists",
            "symbol": symbol,
            "kwarg_names": [],
            "positional": [],
            "params_keys": None,
            "payload": {},
            "has_unresolved": False,
        }

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for al in node.names:
                if f"{node.module}.{al.name}" in ref_symbols:
                    add(
                        node,
                        "ref",
                        f"{node.module}.{al.name}",
                        ref_probe(f"{node.module}.{al.name}"),
                    )
        elif isinstance(node, ast.Name | ast.Attribute):
            ref = scopes.resolve(node)
            if ref and ref.dotted in ref_symbols:
                add(node, "ref", ref.dotted, ref_probe(ref.dotted))
        if isinstance(node, ast.Assign):
            for target in node.targets:
                ref = scopes.resolve(target) if isinstance(target, ast.Attribute) else None
                if ref and ref.dotted.lower() in pin_symbols:
                    value, is_lit = _literal_or_placeholder(node.value)
                    pin = {"value": value if is_lit else "", "is_lit": is_lit, "source": ref.dotted}
                    add(node, "pin_assign", ref.dotted, pin)
        elif isinstance(node, ast.Dict):
            for key, value_node in zip(node.keys, node.values, strict=False):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value.lower() in pin_symbols
                ):
                    value, is_lit = _literal_or_placeholder(value_node)
                    pin = {"value": value if is_lit else "", "is_lit": is_lit, "source": key.value}
                    add(key, "pin_dict", key.value, pin)
        elif isinstance(node, ast.Call):
            symbol = _resolve_post_symbol(node, scopes)
            if symbol:
                add(node, "call", symbol, _call_data(node, symbol, scopes))
    return found


def _line_map_for(plan: PatchPlan, rel_file: str, patched_text: str) -> LineMap | None:
    if not rel_file.endswith((".py", ".pyi")):
        return None
    patches = [p for p in plan.patches if p.file == rel_file and p.role != PatchRole.TEST_MOCK]
    if len(patches) != 1:
        return None
    return build_line_map(patches[0].hunks, patched_text)


def _starts_and_ends_code(site: PlannedSite, original: ast.Module) -> bool:
    """Whether the rebuilt pre-patch file really has code at the position the plan names."""
    spans = [n for n in ast.walk(original) if isinstance(n, ast.expr | ast.stmt)]
    return any(
        (n.lineno, n.col_offset) == (site.start_line, site.start_col) for n in spans
    ) and any((n.end_lineno, n.end_col_offset) == (site.end_line, site.end_col) for n in spans)


def _collect_patched_probes(
    patched_repo: Path,
    spec: ChangeSpec,
    plan: PatchPlan,
    files: dict[str, FileScopes],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str], dict[str, Occurrence]]:
    """Match every planned call site to its one post-patch call.

    Returns (probes, pin_checks, missing, matched). Every ID in `plan.call_ids` ends up in exactly one of
    the three: probed, pin-checked, or in `missing` with the reason it could not be matched.
    Calls that belong to no planned site (other SDK calls in the same file) are never checked.
    """
    evidence = {e.call_id: e for e in plan.call_site_evidence}
    missing: dict[str, str] = {}
    sites: list[PlannedSite] = []
    for call_id in plan.call_ids:
        site = evidence.get(call_id)
        if site is None:
            missing[call_id] = "No pre-patch evidence for this planned call site; cannot match it"
        elif (accepts := _expected_form(site, spec)) is None:
            missing[call_id] = f"No known post-patch form for rule(s) {site.rule_ids}"
        else:
            sites.append(
                PlannedSite(
                    call_id,
                    site.span.file,
                    site.span.start_line,
                    site.span.start_col,
                    site.span.end_line,
                    site.span.end_col,
                    accepts,
                )
            )

    originals: dict[str, list[Occurrence]] = {}
    patched: dict[str, list[Occurrence]] = {}
    line_maps: dict[str, LineMap | None] = {}
    for rel_file in sorted({s.file for s in sites}):
        try:
            text = (patched_repo / rel_file).read_bytes().decode("utf-8")
            scopes = files.get(rel_file) or FileScopes(ast.parse(text), frozenset(_CLIENT_CTORS))
            line_map = _line_map_for(plan, rel_file, text)
            if line_map is None:
                continue
            before = FileScopes(ast.parse(line_map.original_text()), frozenset(_CLIENT_CTORS))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        if not all(_starts_and_ends_code(s, before.tree) for s in sites if s.file == rel_file):
            continue
        line_maps[rel_file] = line_map
        patched[rel_file] = _scan_occurrences(rel_file, scopes, spec)
        originals[rel_file] = _scan_occurrences(rel_file, before, spec)

    matched, unmatched = match_sites(sites, originals, patched, line_maps)
    missing.update(unmatched)

    probes: list[dict[str, Any]] = []
    pin_checks: list[dict[str, Any]] = []
    for call_id, occ in matched.items():
        if occ.kind in ("pin_assign", "pin_dict"):
            pin_checks.append({"call_id": call_id, **occ.data})
        else:
            is_pin_ctor = bool(occ.data.get("is_ctor") and occ.data.get("has_stripe_version"))
            probes.append(
                {
                    **occ.data,
                    "call_id": call_id,
                    "planned_id": call_id,
                    "is_pin_ctor": is_pin_ctor,
                    "file": occ.file,
                    "line": occ.line,
                }
            )
    return probes, pin_checks, missing, matched


def _load_source_files(repo: Path) -> dict[str, FileScopes]:
    """Every parseable non-test Python file of the patched repo."""
    files: dict[str, FileScopes] = {}
    for rel in python_files(repo):
        if _is_test_file(rel) or Path(rel).name == "conftest.py":
            continue
        tree = parse(repo / rel)
        if tree is not None:
            files[rel] = FileScopes(tree, frozenset(_CLIENT_CTORS))
    return files
