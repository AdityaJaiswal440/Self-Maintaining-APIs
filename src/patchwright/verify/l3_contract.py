"""L3 contract, TypedDict, OpenAPI schema, and recorded-HTTP verification (Section 6.5)."""

from __future__ import annotations

import ast
import json
import math
import re
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import jsonschema
from pydantic import Field

from patchwright.patch.sync import _is_test_file
from patchwright.recorder_plugin.patchwright_recorder import (
    read_recorded_requests,
    started_marker,
)
from patchwright.schemas import (
    CallSiteEvidence,
    ChangeSpec,
    CodemodRule,
    ContractCheck,
    EvalHookResult,
    PatchPlan,
    PatchRole,
    RuleKind,
    StaleMockDiagnosis,
    Strict,
    ToolResult,
    ToolStatus,
    VerificationReport,
)
from patchwright.verify import docker_sandbox
from patchwright.verify.l1_static import parse, python_files
from patchwright.verify.l2 import L2Result
from patchwright.verify.l3_arguments import DictContents, dict_contents
from patchwright.verify.l3_forms import FormError, decode_form
from patchwright.verify.l3_global_key import (
    key_dependents,
    removed_global_keys,
    sets_global_key,
)
from patchwright.verify.l3_late_clients import clients_without_the_key, newly_missing_clients
from patchwright.verify.l3_leftovers import Leftover, find_leftovers
from patchwright.verify.l3_response import ResponseTracker
from patchwright.verify.l3_rewrites import unproven_rewrites
from patchwright.verify.l3_scopes import FileScopes
from patchwright.verify.l3_senders import possible_senders
from patchwright.verify.l3_sites import (
    LineMap,
    Occurrence,
    PlannedSite,
    build_line_map,
    match_sites,
)

_CLIENT_CTORS: dict[str, str] = {
    "openai.OpenAI": "openai.OpenAI",
    "openai.AsyncOpenAI": "openai.AsyncOpenAI",
    "stripe.StripeClient": "stripe.StripeClient",
}

_SDK_TRANSPORT_KWARGS = frozenset({
    "api_key",
    "stripe_version",
    "stripe_account",
    "stripe_context",
    "max_network_retries",
    "idempotency_key",
    "content_type",
    "headers",
    "extra_headers",
    "extra_query",
    "extra_body",
    "timeout",
    "options",
})

_API_HOSTS = {"openai": "api.openai.com", "stripe": "api.stripe.com"}

_ISO_PIN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:\.[A-Za-z0-9_-]+)?$")


# pytest: all passed, some tests failed, no tests collected. Anything else did not finish.
_NORMAL_PYTEST_EXITS = frozenset({0, 1, 5})


class RecorderError(Exception):
    """The HTTP recorder did not run properly. `requests` is what it saw before that."""

    def __init__(self, message: str, requests: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.requests = requests


class L3Result(Strict):
    """Aggregated L3 verification checks and uncovered call IDs."""

    checks: list[ContractCheck] = Field(default_factory=list)
    uncovered_call_ids: list[str] = Field(default_factory=list)
    recorded_http_count: int = 0
    warnings: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.uncovered_call_ids and all(c.ok for c in self.checks)


# Standalone script run inside target-venv; imports public SDK symbols only (no customer repo code).
_PROBE_SCRIPT = r'''
import ast
import importlib
import inspect
import json
import sys
import typing
from typing import Any


def _resolve_target(symbol: str) -> tuple[Any, bool]:
    """Return (callable_or_obj, needs_dummy_self)."""
    if symbol.endswith(".__init__") and not symbol.startswith("stripe.StripeClient."):
        return _resolve_target(symbol[: -len(".__init__")])[0], False  # the class is its own signature
    if symbol == "openai.OpenAI.chat.completions.create":
        mod = importlib.import_module("openai.resources.chat.completions")
        return mod.Completions.create, True
    if symbol == "openai.AsyncOpenAI.chat.completions.create":
        mod = importlib.import_module("openai.resources.chat.completions")
        return mod.AsyncCompletions.create, True
    if symbol.startswith("stripe.StripeClient."):
        import stripe
        rest = symbol[len("stripe.StripeClient."):]
        if rest == "__init__":
            return stripe.StripeClient, False
        client = stripe.StripeClient("sk_probe_dummy")
        cur: Any = client
        for part in rest.split("."):
            cur = getattr(cur, part)
        return cur, False

    parts = symbol.split(".")
    for i in range(len(parts), 0, -1):
        mod_name = ".".join(parts[:i])
        try:
            obj: Any = importlib.import_module(mod_name)
            for attr in parts[i:]:
                obj = getattr(obj, attr)
            return obj, False
        except (ImportError, AttributeError):
            continue
    raise ImportError(f"Cannot resolve target symbol {symbol!r} in target-venv")


def _type_checking_imports(mod_file: str) -> dict[str, tuple[str, str]]:
    """Collect `if TYPE_CHECKING: from x import Y` bindings from a module source file."""
    mapping: dict[str, tuple[str, str]] = {}
    try:
        src = open(mod_file, encoding="utf-8").read()
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return mapping
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.If):
            test_src = ast.unparse(stmt.test)
            if "TYPE_CHECKING" not in test_src:
                continue
            for inner in stmt.body:
                if isinstance(inner, ast.ImportFrom) and inner.module:
                    for al in inner.names:
                        asname = al.asname or al.name
                        mapping[asname] = (inner.module, al.name)
    return mapping


def _collect_typeddict_keys(cls: Any, seen: set[Any] | None = None) -> set[str]:
    if seen is None:
        seen = set()
    if cls in seen:
        return set()
    seen.add(cls)
    keys: set[str] = set()
    ann = getattr(cls, "__annotations__", None)
    if isinstance(ann, dict):
        keys.update(str(k) for k in ann)
    for base in getattr(cls, "__bases__", ()):
        if base is not dict and base is not object:
            keys.update(_collect_typeddict_keys(base, seen))
    return keys


def _extract_forward_ref_names(raw_ann: Any) -> list[str]:
    text = repr(raw_ann)
    names: list[str] = []
    idx = 0
    marker = "ForwardRef('"
    while True:
        pos = text.find(marker, idx)
        if pos == -1:
            break
        start = pos + len(marker)
        end = text.find("'", start)
        if end == -1:
            break
        names.append(text[start:end])
        idx = end + 1
    return names


def _resolve_typeddict_keys(fn: Any, param_name: str) -> set[str] | None:
    try:
        hints = typing.get_type_hints(fn, include_extras=True)
        ann = hints.get(param_name)
        if ann is not None:
            args = typing.get_args(ann)
            for arg in (ann, *args):
                for inner in (arg, *typing.get_args(arg)):
                    if hasattr(inner, "__annotations__"):
                        keys = _collect_typeddict_keys(inner)
                        if keys:
                            return keys
    except Exception:
        pass

    raw_ann = getattr(fn, "__annotations__", {}).get(param_name)
    if raw_ann is None:
        return None
    mod = sys.modules.get(getattr(fn, "__module__", ""))
    mod_file = getattr(mod, "__file__", None) if mod else None
    if not mod_file:
        return None
    tc_map = _type_checking_imports(mod_file)
    ref_names = _extract_forward_ref_names(raw_ann)
    if isinstance(raw_ann, str):
        ref_names.append(raw_ann)
    for ref in ref_names:
        if ref in tc_map:
            imp_mod, imp_cls = tc_map[ref]
            try:
                loaded = importlib.import_module(imp_mod)
                td_cls = getattr(loaded, imp_cls)
                keys = _collect_typeddict_keys(td_cls)
                if keys:
                    return keys
            except (ImportError, AttributeError):
                continue
    return None


def main() -> None:
    items = json.loads(sys.stdin.read())
    results = []
    for item in items:
        cid = item["call_id"]
        kind = item["kind"]
        symbol = item["symbol"]
        kw_names = item.get("kwarg_names", [])
        positional = item.get("positional", [])
        params_keys = item.get("params_keys")

        if kind == "attribute_exists":
            try:
                _resolve_target(symbol)
                results.append({"call_id": cid, "sig_ok": True, "sig_detail": f"Resolved {symbol}", "has_var_kw": False, "td_ok": None, "td_detail": ""})
            except Exception as exc:
                results.append({"call_id": cid, "sig_ok": False, "sig_detail": str(exc), "has_var_kw": False, "td_ok": None, "td_detail": ""})
            continue

        try:
            target, needs_self = _resolve_target(symbol)
            sig = inspect.signature(target)
        except Exception as exc:
            results.append({"call_id": cid, "sig_ok": False, "sig_detail": f"Import/signature failure for {symbol}: {exc}", "has_var_kw": False, "td_ok": None, "td_detail": ""})
            continue

        pos_args = [None] * (len(positional) + (1 if needs_self else 0))
        in_order = [p for p in sig.parameters.values() if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        pos_names = [p.name for p in in_order[1 if needs_self else 0:]][: len(positional)]
        for name, argument in zip(pos_names, positional):
            if name == "params":
                params_keys = argument["dict_keys"]
        kw_dict = {k: None for k in kw_names}
        try:
            sig.bind(*pos_args, **kw_dict)
            sig_ok = True
            sig_detail = f"inspect.signature.bind OK for {symbol}"
        except TypeError as exc:
            sig_ok = False
            sig_detail = f"Signature mismatch on {symbol}: {exc}"

        var_kw_param = next((p for p in sig.parameters.values() if p.kind == inspect.Parameter.VAR_KEYWORD), None)
        has_var_kw = var_kw_param is not None
        td_ok = None
        td_detail = ""

        if has_var_kw and var_kw_param is not None:
            allowed = _resolve_typeddict_keys(target, var_kw_param.name)
            if allowed is not None:
                unknown = sorted(set(kw_names) - allowed)
                if unknown:
                    td_ok = False
                    td_detail = f"Unknown parameter(s) {unknown} not in TypedDict for {symbol}"
                else:
                    td_ok = True
                    td_detail = f"All {len(kw_names)} kwarg(s) permitted by Unpack[TypedDict]"
        elif params_keys is not None and "params" in sig.parameters:
            allowed = _resolve_typeddict_keys(target, "params")
            if allowed is not None:
                unknown = sorted(set(params_keys) - allowed)
                if unknown:
                    td_ok = False
                    td_detail = f"Unknown params key(s) {unknown} not in TypedDict for {symbol}"
                else:
                    td_ok = True
                    td_detail = f"All {len(params_keys)} params dict key(s) valid in TypedDict"

        results.append({
            "call_id": cid,
            "sig_ok": sig_ok,
            "sig_detail": sig_detail,
            "has_var_kw": has_var_kw,
            "td_ok": td_ok,
            "td_detail": td_detail,
            "positional_names": pos_names,
        })
    print(json.dumps(results))


if __name__ == "__main__":
    main()
'''


def _literal_or_placeholder(expr: ast.AST) -> tuple[Any, bool]:
    """Return (python_value, is_literal)."""
    try:
        val = ast.literal_eval(expr)
        return val, True
    except (ValueError, TypeError, SyntaxError):
        return "__DYNAMIC_EXPR__", False


def _placeholder_for_schema(prop_schema: dict[str, Any] | None) -> Any:
    if not isinstance(prop_schema, dict):
        return "placeholder"
    ptype = prop_schema.get("type")
    if ptype == "integer":
        return max(1, int(prop_schema.get("minimum", 1)))
    if ptype == "number":
        return 1.0
    if ptype == "boolean":
        return True
    if ptype == "array":
        item_schema = prop_schema.get("items")
        if isinstance(item_schema, dict):
            return [_placeholder_for_schema(item_schema)]
        return []
    if ptype == "object":
        obj: dict[str, Any] = {}
        props = prop_schema.get("properties")
        req = prop_schema.get("required") or []
        if isinstance(props, dict):
            for req_key in req:
                if req_key in props and isinstance(props[req_key], dict):
                    obj[req_key] = _placeholder_for_schema(props[req_key])
        return obj
    enum = prop_schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    return "placeholder"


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
        "explicit": [kw.arg for kw in node.keywords if kw.arg and kw.arg != "params"],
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
    return _described(dict_contents(scopes, node))


def _described(contents: DictContents) -> dict[str, Any]:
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
                is_pin_key = (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value.lower() in pin_symbols
                )
                if is_pin_key:
                    value, is_lit = _literal_or_placeholder(value_node)
                    pin = {"value": value if is_lit else "", "is_lit": is_lit, "source": key.value}
                    add(key, "pin_dict", key.value, pin)
        elif isinstance(node, ast.Call):
            symbol = _resolve_post_symbol(node, scopes)
            if symbol:
                add(node, "call", symbol, _call_data(node, symbol, scopes))
    return found


def _line_map_for(plan: PatchPlan, rel_file: str, patched_text: str) -> LineMap | None:
    patches = [p for p in plan.patches if p.file == rel_file and p.role != PatchRole.TEST_MOCK]
    if len(patches) != 1:
        return None
    return build_line_map(patches[0].hunks, patched_text)


def _starts_and_ends_code(site: PlannedSite, original: ast.Module) -> bool:
    """Whether the rebuilt pre-patch file really has code at the position the plan names."""
    spans = [n for n in ast.walk(original) if isinstance(n, ast.expr | ast.stmt)]
    return any((n.lineno, n.col_offset) == (site.start_line, site.start_col) for n in spans) and any(
        (n.end_lineno, n.end_col_offset) == (site.end_line, site.end_col) for n in spans
    )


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
            text = (patched_repo / rel_file).read_text(encoding="utf-8")
            scopes = files.get(rel_file) or FileScopes(ast.parse(text), frozenset(_CLIENT_CTORS))
            line_map = _line_map_for(plan, rel_file, text)
            if line_map is None:
                continue
            before = FileScopes(ast.parse(line_map.original_text()), frozenset(_CLIENT_CTORS))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        ast.increment_lineno(before.tree, -line_map.shift)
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


def leftover_checks(
    spec: ChangeSpec,
    patched_repo: Path,
    files: dict[str, FileScopes] | None = None,
    matched: dict[str, Occurrence] | None = None,
    *,
    plan: PatchPlan,
) -> list[ContractCheck]:
    """Failed checks for old usage covered by the spec that the plan did not migrate, for
    calls that need a module-level API key the plan removes, and for clients added without it."""
    files = _load_source_files(patched_repo) if files is None else files
    planned = {occ.node for occ in (matched or {}).values() if occ.node}
    found = {(item.file, item.line): item for item in find_leftovers(files, spec, planned)}
    for rel, node, reason in key_dependents(files, removed_global_keys(spec, plan)):
        line, code = getattr(node, "lineno", 1), " ".join(ast.unparse(node).split())[:100]
        found.setdefault((rel, line), Leftover(rel, line, f"{reason}: `{code}`"))
    checks = [
        ContractCheck(
            call_id=f"leftover:{item.file}:{item.line}",
            method="sdk_signature",
            ok=False,
            detail=f"Old usage outside the plan: {item.detail}",
        )
        for item in sorted(found.values())
    ]
    checks += _keyless_client_checks(plan, patched_repo, files)
    for rel in python_files(patched_repo):
        if rel in files or _is_test_file(rel) or Path(rel).name == "conftest.py":
            continue
        if spec.sdk_package.encode() in (patched_repo / rel).read_bytes():
            detail = f"File uses {spec.sdk_package} but cannot be parsed, so it was not checked"
            checks.append(
                ContractCheck(
                    call_id=f"leftover:{rel}:1", method="sdk_signature", ok=False, detail=detail
                )
            )
    return checks


def _keyless_client_checks(
    plan: PatchPlan, repo: Path, files: dict[str, FileScopes]
) -> list[ContractCheck]:
    """Failed checks for clients the patch adds without the key that the original code sets."""
    originals = dict(files)
    added: list[tuple[str, int, str, str]] = []
    for rel in sorted({p.file for p in plan.patches if p.role != PatchRole.TEST_MOCK}):
        versions = _before_and_after(plan, repo, rel)
        if isinstance(versions, str):
            continue  # every planned call in this file is reported as not located
        if rel in files:  # not test code
            originals[rel] = versions[0]
        added += [
            (rel, call.lineno, ast.unparse(call), sdk)
            for call, sdk in clients_without_the_key(*versions)
        ]
    key_files = {
        sdk: sorted(rel for rel, scopes in originals.items() if sets_global_key(scopes, sdk))
        for sdk in {sdk for *_, sdk in added}
    }
    return [
        ContractCheck(
            call_id=f"client:{rel}:{line}",
            method="sdk_signature",
            ok=False,
            detail=f"The patch adds `{code}` without the key that the original code sets in "
            f"{', '.join(key_files[sdk])}",
        )
        for rel, line, code, sdk in added
        if key_files[sdk]
    ]


def _missing_client_checks(plan: PatchPlan, repo: Path) -> list[ContractCheck]:
    """Failed checks for functions that depend on a client the patch only creates later."""
    checks: list[ContractCheck] = []
    for rel in sorted({p.file for p in plan.patches if p.role != PatchRole.TEST_MOCK}):
        versions = _before_and_after(plan, repo, rel)
        if isinstance(versions, str):
            continue  # every planned call in this file is reported as not located
        checks += [
            ContractCheck(
                call_id=f"client:{rel}:{line}",
                method="sdk_signature",
                ok=False,
                detail=f"`{name}` may not exist yet when this function runs: the patch creates it, "
                "or first uses it, somewhere that does not always run before",
            )
            for line, name in newly_missing_clients(*versions)
        ]
    return checks


def _before_and_after(
    plan: PatchPlan, repo: Path, rel: str
) -> tuple[FileScopes, FileScopes] | str:
    """A patched file as it was before and as it is now, or why that cannot be told."""
    try:
        text = (repo / rel).read_text(encoding="utf-8")
        patched = FileScopes(ast.parse(text), frozenset(_CLIENT_CTORS))
        line_map = _line_map_for(plan, rel, text)
        if line_map is None:
            return "the plan's diff does not fit the file"
        original = FileScopes(ast.parse(line_map.original_text()), frozenset(_CLIENT_CTORS))
    except (OSError, SyntaxError, ValueError) as exc:
        return str(exc)
    return original, patched


def _rewrite_checks(
    spec: ChangeSpec, plan: PatchPlan, repo: Path, matched: dict[str, Occurrence]
) -> list[ContractCheck]:
    """Failed checks for `r["x"]` -> `r.x` changes on something not proven to be a response."""
    if not any(r.kind == RuleKind.RESPONSE_ATTR_ACCESS for r in spec.deterministic_codemod_rule):
        return []
    checks: list[ContractCheck] = []
    for rel in sorted({p.file for p in plan.patches if p.role != PatchRole.TEST_MOCK}):
        versions = _before_and_after(plan, repo, rel)
        if isinstance(versions, str):
            detail = f"Cannot check which response accesses were rewritten in {rel}: {versions}"
            checks.append(
                ContractCheck(
                    call_id=f"rewrite:{rel}:1", method="sdk_signature", ok=False, detail=detail
                )
            )
            continue
        planned = {(o.line, o.col) for o in matched.values() if o.file == rel and o.kind == "call"}
        unproven = unproven_rewrites(*versions, planned)
        for line, code in dict.fromkeys((node.lineno, ast.unparse(node)) for node in unproven):
            detail = (
                f"The patch rewrote a dict access to `{code}`, but this is not proven to be an "
                "SDK response in this function"
            )
            checks.append(
                ContractCheck(
                    call_id=f"rewrite:{rel}:{line}", method="sdk_signature", ok=False, detail=detail
                )
            )
    return checks


def _response_checks(
    spec: ChangeSpec, matched: dict[str, Occurrence], files: dict[str, FileScopes]
) -> list[ContractCheck]:
    """Failed checks for migrated calls whose response may still be used the old way."""
    if not any(r.kind == RuleKind.RESPONSE_ATTR_ACCESS for r in spec.deterministic_codemod_rule):
        return []
    sources: dict[str, list[ast.Call]] = {}
    for call_id, occ in matched.items():
        is_api_call = occ.kind == "call" and not occ.data["is_ctor"] and occ.file in files
        if is_api_call and isinstance(occ.node, ast.Call):
            sources[call_id] = [occ.node]
    if not sources:
        return []
    tracker = ResponseTracker(files, spec.sdk_package)
    if not tracker.problems([node for nodes in sources.values() for node in nodes]):
        return []
    return [
        ContractCheck(call_id=call_id, method="sdk_signature", ok=False, detail=problem)
        for call_id, nodes in sources.items()
        for problem in tracker.problems(nodes)
    ]


def _metadata_as_sent(metadata: Any, props: Any) -> Any:
    """Stripe sends metadata as text: a plain number in a text field arrives as a string.

    Everything else (lists, dicts, None, booleans) is left as it is, for the schema to judge.
    """
    schema = props.get("metadata") if isinstance(props, dict) else None
    if not isinstance(metadata, dict) or not isinstance(schema, dict):
        return metadata
    known, other = schema.get("properties") or {}, schema.get("additionalProperties")

    def as_sent(key: Any, value: Any) -> Any:
        field = known.get(key, other)
        is_text = isinstance(field, dict) and field.get("type") == "string"
        is_number = type(value) in (int, float) and math.isfinite(value)  # bool is not a number
        return str(value) if is_text and is_number else value

    return {key: as_sent(key, value) for key, value in metadata.items()}


def _validate_payload_against_schema(
    call_id: str,
    payload: dict[str, tuple[Any, bool]],
    spec: ChangeSpec,
) -> ContractCheck | None:
    delta = spec.contract_schema_delta
    if delta is None:
        return None

    filtered = {k: v for k, v in payload.items() if k not in _SDK_TRANSPORT_KWARGS}
    for removed in delta.removed_request_params:
        if removed in filtered:
            return ContractCheck(
                call_id=call_id,
                method="openapi_request",
                ok=False,
                detail=f"Removed request parameter {removed!r} still present in call payload",
            )

    for req_param in delta.added_required_request_params:
        if req_param not in filtered:
            return ContractCheck(
                call_id=call_id,
                method="openapi_request",
                ok=False,
                detail=f"Added required request parameter {req_param!r} missing from call payload",
            )

    if delta.request_body_schema is None:
        return ContractCheck(
            call_id=call_id,
            method="openapi_request",
            ok=True,
            detail="Contract param delta checks passed",
        )

    schema = delta.request_body_schema
    props = schema.get("properties") if isinstance(schema, dict) else None
    concrete_payload: dict[str, Any] = {}
    for k, (val, is_lit) in filtered.items():
        if is_lit:
            is_metadata = k == "metadata" and spec.sdk_package == "stripe"
            concrete_payload[k] = _metadata_as_sent(val, props) if is_metadata else val
        else:
            prop_schema = props.get(k) if isinstance(props, dict) else None
            concrete_payload[k] = _placeholder_for_schema(prop_schema)

    try:
        jsonschema.validate(instance=concrete_payload, schema=schema)
        return ContractCheck(
            call_id=call_id,
            method="openapi_request",
            ok=True,
            detail=f"Payload matches OpenAPI request schema ({len(concrete_payload)} field(s))",
        )
    except jsonschema.ValidationError as exc:
        return ContractCheck(
            call_id=call_id,
            method="openapi_request",
            ok=False,
            detail=f"OpenAPI request schema violation: {exc.message}",
        )


def _may_miss_required(probe: dict[str, Any], spec: ChangeSpec) -> bool:
    """A required key that is only set on some paths is missing on the others."""
    delta = spec.contract_schema_delta
    if delta is None:
        return False
    required = (delta.request_body_schema or {}).get("required", [])
    return bool({*required, *delta.added_required_request_params} & {*probe["maybe_keys"]})


def _body_keys(probe: dict[str, Any]) -> set[str] | None:
    """Request-body keys a probed call sends, or None if they cannot be known exactly."""
    if probe["kind"] != "callable" or probe.get("is_ctor") or probe["has_unresolved"]:
        return None
    if probe.get("maybe_keys"):
        return None
    if probe["params_keys"] is not None:
        return set(probe["params_keys"])
    return {k for k in probe["kwarg_names"] if k not in _SDK_TRANSPORT_KWARGS}


def _same_value(sent: Any, literal: Any) -> bool:
    """Whether a literal in the code is sent as this value. Forms and metadata send text."""
    if isinstance(sent, dict) and isinstance(literal, dict):
        return sent.keys() == literal.keys() and all(_same_value(sent[k], literal[k]) for k in sent)
    if isinstance(sent, list) and isinstance(literal, list | tuple):
        return len(sent) == len(literal) and all(map(_same_value, sent, literal))
    if isinstance(sent, bool) or isinstance(literal, bool):
        return str(sent).lower() == str(literal).lower()
    return sent == literal or str(sent) == str(literal)


def _may_have_sent(call: dict[str, Any], body: dict[str, Any]) -> bool:
    """False only if a call certainly sends something other than this body."""
    if call.get("is_ctor") or call["kind"] != "callable":
        return False
    fixed = set(call["explicit"]) if call["has_unresolved"] else set(call["payload"])
    for key in fixed - _SDK_TRANSPORT_KWARGS - set(call["maybe_keys"]):
        value, is_literal = call["payload"][key]
        if key in body:
            if is_literal and not _same_value(body[key], value):
                return False
        elif is_literal and value not in (None, [], {}):  # the SDKs leave out empty values
            return False
    unknown_keys = call["has_unresolved"] or "extra_body" in call["payload"]
    return unknown_keys or body.keys() <= call["payload"].keys()


def _linked_call_id(
    body: dict[str, Any], probes: list[dict[str, Any]], unplanned: list[dict[str, Any]]
) -> str | None:
    """The one planned call that this recorded body can only have come from, if there is one.

    Same top-level keys, and the same value wherever the call passes a literal. If any other call,
    planned or not, could have sent it too, the link is ambiguous and not made.
    """
    owners = set()
    for probe in probes:
        keys = _body_keys(probe)
        if keys is None or keys != set(body):
            continue
        literals = {k: v for k, (v, is_lit) in probe["payload"].items() if is_lit and k in keys}
        if all(_same_value(body[k], v) for k, v in literals.items()):
            owners.add(probe["planned_id"])
    if len(owners) != 1 or any(_may_have_sent(call, body) for call in unplanned):
        return None
    owner = owners.pop()
    others = (p for p in probes if p["planned_id"] != owner and "explicit" in p)
    return None if any(_may_have_sent(other, body) for other in others) else owner


def _unplanned_senders(
    repo: Path, spec: ChangeSpec, files: dict[str, FileScopes], planned: set[ast.AST | None]
) -> list[dict[str, Any]]:
    """Every call outside the plan, tests included, that may reach the spec's endpoint."""
    delta = spec.contract_schema_delta
    if delta is None or not delta.path or not delta.path.strip("/"):
        return []
    anything = {"kind": "callable", "payload": {}, "maybe_keys": [], "explicit": []}
    found: list[dict[str, Any]] = []
    for rel in python_files(repo):
        scopes = files.get(rel)
        if scopes is None:
            tree = parse(repo / rel)
            if tree is None:
                if spec.sdk_package.encode() in (repo / rel).read_bytes():
                    found.append({**anything, "has_unresolved": True})
                continue
            scopes = FileScopes(tree, frozenset(_CLIENT_CTORS))
        for node, raw_body in possible_senders(scopes, spec.sdk_package, delta.path):
            if node in planned:
                continue
            if raw_body is not None:
                call = {**anything, "has_unresolved": False}
                _add_fields(call, _described(raw_body))
            elif isinstance(node, ast.Call):
                call = _call_data(node, "", scopes)
                for argument in call["positional"]:
                    if not argument["value"][1] or isinstance(argument["value"][0], dict):
                        _add_fields(call, argument["dict"])
            else:
                call = {**anything, "has_unresolved": True}
            found.append(call)
    return found


def _recording_decides_coverage(
    rec_checks: list[ContractCheck], call_id: str, *, complete: bool = True
) -> bool | None:
    """True/False if recordings linked to this call passed/failed; None if none are linked.

    If the recorder did not finish (`complete=False`) its recordings can fail a call, never cover it.
    """
    linked = [c for c in rec_checks if c.call_id == call_id]
    if not all(c.ok for c in linked):
        return False
    return True if linked and complete else None


def _is_spec_endpoint(entry: dict[str, Any], spec: ChangeSpec) -> bool:
    """Same host, method and whole path. `{id}` in a spec path stands for one path segment."""
    delta = spec.contract_schema_delta
    if delta is None or not delta.path or not delta.http_method:
        return False
    try:
        url = urlsplit(str(entry.get("url", "")))
    except ValueError:
        return False
    parts = re.split(r"\{[^{}]*\}", delta.path)
    return (
        url.hostname == _API_HOSTS.get(spec.sdk_package, "")
        and str(entry.get("method", "")).upper() == delta.http_method.upper()
        and re.fullmatch("[^/]+".join(re.escape(part) for part in parts), url.path) is not None
    )


def _validate_recorded_requests(
    recorded: list[dict[str, Any]],
    spec: ChangeSpec,
    probes: list[dict[str, Any]] | None = None,
    unplanned: list[dict[str, Any]] | None = None,
) -> list[ContractCheck]:
    """Validate recordings. One is attributed to a planned call only if it links to it uniquely.

    A recording that cannot be linked is kept as extra evidence under `recorded_http:<n>`; it
    never covers a call. Every failed recording is a failed check, linked or not.
    """
    delta = spec.contract_schema_delta
    if not recorded or delta is None:
        return []
    checks: list[ContractCheck] = []
    for idx, entry in enumerate(recorded):
        if not _is_spec_endpoint(entry, spec):
            continue
        method = str(entry.get("method", "")).upper()
        body = entry.get("body")
        cid = f"recorded_http:{idx}"
        if isinstance(body, dict) and entry.get("encoding") == "form":
            try:
                body = decode_form(body, delta.request_body_schema or {})
            except FormError as exc:
                detail = f"Recorded form data cannot be decoded: {exc}"
                checks.append(
                    ContractCheck(call_id=cid, method="recorded_http", ok=False, detail=detail)
                )
                continue
        if isinstance(body, dict):
            cid = _linked_call_id(body, probes or [], unplanned or []) or cid
        if not isinstance(body, dict):
            checks.append(
                ContractCheck(
                    call_id=cid,
                    method="recorded_http",
                    ok=False,
                    detail="Recorded HTTP body is not a structured object",
                )
            )
            continue
        if delta.request_body_schema is not None:
            try:
                jsonschema.validate(instance=body, schema=delta.request_body_schema)
                checks.append(
                    ContractCheck(
                        call_id=cid,
                        method="recorded_http",
                        ok=True,
                        detail=f"Recorded {method} {delta.path} matches OpenAPI schema",
                    )
                )
            except jsonschema.ValidationError as exc:
                checks.append(
                    ContractCheck(
                        call_id=cid,
                        method="recorded_http",
                        ok=False,
                        detail=f"Recorded HTTP schema mismatch: {exc.message}",
                    )
                )
    return checks


def run_recorded_http_in_sandbox(
    patched_repo: Path,
    target_sandbox_venv: Path,
    run_dir: Path,
) -> list[dict[str, Any]]:
    """Run pytest inside the networkless Docker sandbox with patchwright_recorder active.

    Raises RecorderError if the plugin never started or pytest did not finish normally.
    """
    image = docker_sandbox.find_image()
    rec_plugin_dir = Path(__file__).resolve().parents[1] / "recorder_plugin"
    rec_out_dir = run_dir / "l3_recorder"
    rec_out_dir.mkdir(parents=True, exist_ok=True)
    rec_out_dir.chmod(0o777)
    host_jsonl = rec_out_dir / "recorded_http.jsonl"
    marker = started_marker(host_jsonl)
    host_jsonl.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(dir=run_dir) as tmp:
        log_dir = Path(tmp)
        execution = docker_sandbox.run_tests(
            "l3_recorded_http",
            image,
            patched_repo,
            target_sandbox_venv,
            log_dir,
            writable_copy=False,
            extra_mounts=[
                (rec_plugin_dir, "/opt/patchwright_recorder", "ro"),
                (rec_out_dir, "/rec", "rw"),
            ],
            extra_env={
                "PYTHONPATH": "/opt/patchwright_recorder",
                "PATCHWRIGHT_RECORDER_STUB": "1",
                "PATCHWRIGHT_RECORDER_OUT": "/rec/recorded_http.jsonl",
            },
            extra_pytest_args=["-p", "patchwright_recorder"],
        )
        output = " ".join(docker_sandbox.read_output(Path(execution.log_path)).split())[-300:]
    requests = read_recorded_requests(host_jsonl)
    if not marker.is_file():
        raise RecorderError(f"the recorder plugin never started; pytest said: {output}", requests)
    if execution.exit_code not in _NORMAL_PYTEST_EXITS:
        reason = f"pytest stopped abnormally (exit code {execution.exit_code})"
        raise RecorderError(f"{reason}; pytest said: {output}", requests)
    return requests


def run_l3(
    *,
    spec: ChangeSpec,
    plan: PatchPlan,
    patched_repo: Path,
    target_python: Path,
    recorded_requests: list[dict[str, Any]] | None = None,
    recordings_complete: bool = True,
    sandbox_live_runner: Callable[[ChangeSpec, Path], list[ContractCheck]] | None = None,
) -> L3Result:
    """
    Execute L3 verification:
      1. SDK inspect.signature + Unpack[TypedDict] validation inside target-venv
      2. OpenAPI request_body_schema validation via jsonschema
      3. Recorded HTTP payload validation (if captured)
      4. Optional live sandbox runner (off by default)
    """
    files = _load_source_files(patched_repo)
    probes, pin_checks, missing, matched = _collect_patched_probes(patched_repo, spec, plan, files)
    checks: list[ContractCheck] = _response_checks(spec, matched, files)
    checks += _missing_client_checks(plan, patched_repo)
    checks += _rewrite_checks(spec, plan, patched_repo, matched)
    checks += leftover_checks(spec, patched_repo, files, matched, plan=plan)
    uncovered: list[str] = [c.call_id for c in checks]
    warnings: list[str] = []

    # Validate API version pins deterministically
    for pin_item in pin_checks:
        cid = pin_item["call_id"]
        val = str(pin_item["value"])
        if pin_item["is_lit"] and _ISO_PIN_RE.match(val):
            try:
                date.fromisoformat(val.split(".")[0])
                checks.append(
                    ContractCheck(
                        call_id=cid,
                        method="sdk_signature",
                        ok=True,
                        detail=f"Valid ISO API version pin {pin_item['source']}={val}",
                    )
                )
            except ValueError as exc:
                checks.append(
                    ContractCheck(
                        call_id=cid,
                        method="sdk_signature",
                        ok=False,
                        detail=f"Invalid API version pin date {val!r}: {exc}",
                    )
                )
                uncovered.append(cid)
        else:
            checks.append(
                ContractCheck(
                    call_id=cid,
                    method="sdk_signature",
                    ok=False,
                    detail=f"Dynamic or unparseable version pin at {pin_item['source']}",
                )
            )
            uncovered.append(cid)

    # Probe callable signatures & TypedDicts in target-venv
    probe_results_by_id: dict[str, dict[str, Any]] = {}
    if probes:
        proc = subprocess.run(
            [str(target_python), "-c", _PROBE_SCRIPT],
            input=json.dumps([_probe_input(probe) for probe in probes]),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"L3 target-venv probe failed: {proc.stderr.strip()}")
        for row in json.loads(proc.stdout):
            probe_results_by_id[row["call_id"]] = row
        for probe in probes:
            row = probe_results_by_id.get(probe["call_id"], {})
            _name_positional_arguments(probe, row.get("positional_names", []))

    recorded = list(recorded_requests or [])
    planned_nodes = {occ.node for occ in matched.values()}
    unplanned = _unplanned_senders(patched_repo, spec, files, planned_nodes) if recorded else []
    rec_checks = _validate_recorded_requests(recorded, spec, probes, unplanned)
    checks.extend(rec_checks)

    for probe in probes:
        key, cid = probe["call_id"], probe["planned_id"]
        if probe["kind"] == "attribute_exists":
            row = probe_results_by_id.get(key)
            ok = bool(row and row["sig_ok"])
            detail = row["sig_detail"] if row else f"Missing probe result for {cid}"
            checks.append(ContractCheck(call_id=cid, method="sdk_signature", ok=ok, detail=detail))
            if not ok:
                uncovered.append(cid)
            continue

        row = probe_results_by_id.get(key)
        if row is None:
            checks.append(
                ContractCheck(
                    call_id=cid,
                    method="sdk_signature",
                    ok=False,
                    detail="No target-venv probe output",
                )
            )
            uncovered.append(cid)
            continue

        sig_ok = bool(row["sig_ok"])
        checks.append(
            ContractCheck(call_id=cid, method="sdk_signature", ok=sig_ok, detail=row["sig_detail"])
        )

        td_ok = row["td_ok"]
        if td_ok is not None:
            checks.append(
                ContractCheck(
                    call_id=cid,
                    method="typed_dict_params",
                    ok=bool(td_ok),
                    detail=row["td_detail"],
                )
            )

        schema_check: ContractCheck | None = None
        if not probe.get("is_pin_ctor") and not probe.get("is_ctor"):
            schema_check = _validate_payload_against_schema(cid, probe["payload"], spec)
            if schema_check is not None:
                checks.append(schema_check)

        # Coverage rule (Section 6.5 step 5):
        # - Every check that ran for cid must pass.
        # - If **kwargs (has_var_kw) is present, VAR_KEYWORD bind alone never counts:
        #   require typed_dict_params==True or openapi_request==True or recorded_http==True.
        recording_ok = _recording_decides_coverage(
            rec_checks, cid, complete=recordings_complete
        )
        call_failed = (
            not sig_ok
            or (td_ok is False)
            or (schema_check is not None and not schema_check.ok)
            or probe["has_unresolved"]
            or _may_miss_required(probe, spec)
            or recording_ok is False
        )
        if row["has_var_kw"]:
            non_trivial_ok = (
                (td_ok is True)
                or (schema_check is not None and schema_check.ok)
                or recording_ok is True
            )
        else:
            non_trivial_ok = sig_ok or (td_ok is True) or (schema_check is not None and schema_check.ok)

        if call_failed or not non_trivial_ok:
            uncovered.append(cid)

    if sandbox_live_runner is not None:
        live_checks = sandbox_live_runner(spec, patched_repo)
        checks.extend(live_checks)
        for lc in live_checks:
            if not lc.ok and lc.call_id not in uncovered:
                uncovered.append(lc.call_id)

    # Every planned call site must have been matched to a real post-patch call. One that was not
    # is a call the patch lost or changed into something L3 cannot see: fail closed.
    for planned_cid, reason in missing.items():
        checks.append(
            ContractCheck(call_id=planned_cid, method="sdk_signature", ok=False, detail=reason)
        )
        uncovered.append(planned_cid)
        warnings.append(f"Call site {planned_cid} produced no post-patch L3 probe: {reason}")

    # Fail closed if no L3 checks exist at all
    if not checks:
        warnings.append("No L3 contract checks executed; failing closed.")
        uncovered.extend(cid for cid in plan.call_ids if cid not in uncovered)

    dedup_uncovered = list(dict.fromkeys(uncovered))
    return L3Result(
        checks=checks,
        uncovered_call_ids=dedup_uncovered,
        recorded_http_count=len(recorded),
        warnings=warnings,
    )


def build_verification_report(
    *,
    base_sdk_resolved: str | None,
    target_sdk_resolved: str | None,
    l1_ruff: ToolResult,
    l1_types: ToolResult,
    l2: L2Result | None,
    l3: L3Result | None,
    nondeterminism_eval: EvalHookResult | None = None,
) -> VerificationReport:
    """Apply Section 6.5 final gate rules to compute PASS / PASS_DRAFT_ONLY / FAIL_CLOSED."""
    eval_res = nondeterminism_eval or EvalHookResult(status="NOT_APPLICABLE")
    skipped = ToolResult(tool="pytest", status=ToolStatus.SKIPPED, ok=False, summary="Not run")
    base_tests = l2.base_tests if l2 else skipped
    patched_tests = l2.patched_tests if l2 else skipped
    stale_mock = (
        l2.stale_mock
        if l2
        else StaleMockDiagnosis(classification="NONE", explanation="L2 not run")
    )

    reasons: list[str] = []
    l1_ok = l1_ruff.ok and l1_types.ok
    if not l1_ok:
        reasons.append("L1 static checks failed")

    l2_ok = False
    if l2 is not None:
        if l2.status in ("L2_PASS", "STALE_MOCK_RESOLVED"):
            l2_ok = True
        elif l2.status == "BASE_BROKEN":
            l2_ok = True
            reasons.append("Base tests broken; requiring complete L3 coverage")
        else:
            reasons.append(f"L2 failed with status {l2.status}")
    else:
        reasons.append("L2 did not run")

    l3_ok = l3 is not None and not l3.uncovered_call_ids and bool(l3.checks) and all(c.ok for c in l3.checks)
    if not l3_ok:
        reasons.append(
            f"L3 coverage/validation incomplete (uncovered={l3.uncovered_call_ids if l3 else 'not run'})"
        )

    if l1_ok and l2_ok and l3_ok:
        if eval_res.status in ("NOT_APPLICABLE", "PASSED"):
            verdict = "PASS"
        elif eval_res.status == "UNVERIFIED":
            verdict = "PASS_DRAFT_ONLY"
            reasons.append("Nondeterministic behavior unverified without .patchwright/evals.yaml")
        else:
            verdict = "FAIL_CLOSED"
            reasons.append(f"Eval hook reported {eval_res.status}")
    else:
        verdict = "FAIL_CLOSED"

    return VerificationReport(
        base_sdk_resolved=base_sdk_resolved,
        target_sdk_resolved=target_sdk_resolved,
        l1_ruff=l1_ruff,
        l1_types=l1_types,
        l2_base_tests=base_tests,
        l2_patched_tests=patched_tests,
        l2_stale_mock=stale_mock,
        l3_checks=l3.checks if l3 else [],
        l3_uncovered_call_ids=l3.uncovered_call_ids if l3 else [],
        nondeterminism_eval=eval_res,
        verdict=verdict,
        verdict_reasons=reasons,
        created_at=datetime.now(UTC),
    )
