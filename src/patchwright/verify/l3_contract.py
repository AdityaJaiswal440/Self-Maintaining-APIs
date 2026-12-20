"""L3 contract, TypedDict, OpenAPI schema, and recorded-HTTP verification (Section 6.5)."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import jsonschema
from pydantic import Field

from patchwright.recorder_plugin.patchwright_recorder import read_recorded_requests
from patchwright.schemas import (
    ChangeSpec,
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
from patchwright.verify.l2 import L2Result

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

_ISO_PIN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:\.[A-Za-z0-9_-]+)?$")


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
        pos_count = int(item.get("positional_count", 0))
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

        pos_args = [None] * (pos_count + (1 if needs_self else 0))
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
        })
    print(json.dumps(results))


if __name__ == "__main__":
    main()
'''


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted(node.value)
        if parent:
            return f"{parent}.{node.attr}"
    return None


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


def _extract_dict_kv(
    expr: ast.AST,
    assignments: dict[str, list[tuple[int, ast.expr]]],
    before_line: int,
    *,
    depth: int = 0,
    visited: frozenset[str] = frozenset(),
) -> tuple[dict[str, tuple[Any, bool]], bool]:
    if isinstance(expr, ast.Dict):
        out: dict[str, tuple[Any, bool]] = {}
        resolved = True
        for k, v in zip(expr.keys, expr.values, strict=False):
            if k is None:
                sub, ok = _extract_dict_kv(v, assignments, before_line, depth=depth, visited=visited)
                out.update(sub)
                resolved = resolved and ok
            elif isinstance(k, ast.Constant) and isinstance(k.value, str):
                out[k.value] = _literal_or_placeholder(v)
            else:
                resolved = False
        return out, resolved
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict":
        out = {kw.arg: _literal_or_placeholder(kw.value) for kw in expr.keywords if kw.arg}
        ok = not expr.args and not any(kw.arg is None for kw in expr.keywords)
        return out, ok
    if isinstance(expr, ast.Name) and depth < 3 and expr.id not in visited:
        cands = [(ln, val) for ln, val in assignments.get(expr.id, []) if ln <= before_line]
        if cands:
            ln, val_expr = cands[-1]
            return _extract_dict_kv(val_expr, assignments, ln, depth=depth + 1, visited=visited | {expr.id})
    return {}, False


def _collect_module_assignments(tree: ast.Module) -> tuple[dict[str, str], dict[str, str], dict[str, list[tuple[int, ast.expr]]]]:
    aliases: dict[str, str] = {}
    var_types: dict[str, str] = {}
    assignments: dict[str, list[tuple[int, ast.expr]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                asname = al.asname or al.name.split(".")[0]
                aliases[asname] = al.name if al.asname else al.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            for al in node.names:
                if al.name != "*":
                    asname = al.asname or al.name
                    aliases[asname] = f"{node.module}.{al.name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault(target.id, []).append((node.lineno, node.value))
                    if isinstance(node.value, ast.Call):
                        callee = _dotted(node.value.func)
                        resolved = aliases.get(callee, callee) if callee else None
                        if resolved in _CLIENT_CTORS:
                            var_types[target.id] = _CLIENT_CTORS[resolved]
    return aliases, var_types, assignments


def _resolve_post_symbol(
    node: ast.Call, aliases: dict[str, str], var_types: dict[str, str]
) -> str | None:
    dotted = _dotted(node.func)
    if not dotted:
        return None
    parts = dotted.split(".")
    if parts[0] in var_types:
        return ".".join([var_types[parts[0]], *parts[1:]])
    if parts[0] == "self" and len(parts) >= 2 and parts[1] == "client":
        if "openai.OpenAI" in var_types.values():
            return ".".join(["openai.OpenAI", *parts[2:]])
        if "openai.AsyncOpenAI" in var_types.values():
            return ".".join(["openai.AsyncOpenAI", *parts[2:]])
        if "stripe.StripeClient" in var_types.values():
            return ".".join(["stripe.StripeClient", *parts[2:]])
    if parts[0] in aliases:
        head = aliases[parts[0]]
        if head in _CLIENT_CTORS and len(parts) == 1:
            return f"{head}.__init__"
        return ".".join([head, *parts[1:]])
    return dotted


def _collect_patched_probes(
    patched_repo: Path,
    spec: ChangeSpec,
    plan: PatchPlan,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract target-venv probes and pin/attribute checks for patched call sites."""
    patched_files = sorted(
        {
            p.file
            for p in plan.patches
            if p.role != PatchRole.TEST_MOCK and p.file.endswith(".py")
        }
    )
    rules = spec.deterministic_codemod_rule
    target_new_symbols = {
        r.new_symbol for r in rules if r.new_symbol
    }
    vendor_prefix = f"{spec.vendor.value}."

    probes: list[dict[str, Any]] = []
    pin_checks: list[dict[str, Any]] = []
    used_call_ids: set[str] = set()
    plan_call_ids = list(plan.call_ids)

    def _next_call_id(fallback_prefix: str) -> str:
        for cid in plan_call_ids:
            if cid not in used_call_ids:
                used_call_ids.add(cid)
                return cid
        return fallback_prefix

    for rel_file in patched_files:
        fpath = patched_repo / rel_file
        if not fpath.is_file():
            continue
        try:
            tree = ast.parse(fpath.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        aliases, var_types, assignments = _collect_module_assignments(tree)

        # Check imports updated via RENAME_IMPORT
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for al in node.names:
                    full_sym = f"{node.module}.{al.name}"
                    if full_sym in target_new_symbols:
                        cid = _next_call_id(f"import:{rel_file}:{node.lineno}")
                        probes.append(
                            {
                                "call_id": cid,
                                "kind": "attribute_exists",
                                "symbol": full_sym,
                                "kwarg_names": [],
                                "positional_count": 0,
                                "params_keys": None,
                                "payload": {},
                                "has_unresolved": False,
                            }
                        )
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Attribute):
                        sym_t = _dotted(t)
                        if sym_t:
                            head = aliases.get(sym_t.split(".")[0], sym_t.split(".")[0])
                            resolved_t = ".".join([head, *sym_t.split(".")[1:]])
                            if any(
                                r.kind == RuleKind.REPLACE_API_VERSION_PIN
                                and r.match_symbol == resolved_t
                                for r in rules
                            ):
                                cid = _next_call_id(f"pin:{rel_file}:{node.lineno}")
                                pin_val, is_lit = _literal_or_placeholder(node.value)
                                pin_checks.append(
                                    {
                                        "call_id": cid,
                                        "value": pin_val if is_lit else "",
                                        "is_lit": is_lit,
                                        "source": resolved_t,
                                    }
                                )
            elif isinstance(node, ast.Dict):
                for k_node, v_node in zip(node.keys, node.values, strict=False):
                    if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str) and any(
                        r.kind == RuleKind.REPLACE_API_VERSION_PIN
                        and r.match_symbol.lower() == k_node.value.lower()
                        for r in rules
                    ):
                        cid = _next_call_id(f"pin:{rel_file}:{k_node.lineno}")
                        pin_val, is_lit = _literal_or_placeholder(v_node)
                        pin_checks.append(
                            {
                                "call_id": cid,
                                "value": pin_val if is_lit else "",
                                "is_lit": is_lit,
                                "source": k_node.value,
                            }
                        )

        # Check calls in patched files
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            sym = _resolve_post_symbol(node, aliases, var_types)
            if not sym:
                continue
            matches_spec = (
                sym.startswith(vendor_prefix)
                or any(
                    ns.startswith("client.") and sym.endswith(ns[len("client.") :])
                    for ns in target_new_symbols
                )
            )
            if not matches_spec:
                continue
            # Ignore ctor calls unless REPLACE_API_VERSION_PIN / stripe_version is checked
            if sym.endswith(".__init__"):
                has_ver_kw = any(kw.arg == "stripe_version" for kw in node.keywords)
                if has_ver_kw and any(r.kind == RuleKind.REPLACE_API_VERSION_PIN for r in rules):
                    cid = _next_call_id(f"pin_ctor:{rel_file}:{node.lineno}")
                    kw_names = [kw.arg for kw in node.keywords if kw.arg]
                    probes.append(
                        {
                            "call_id": cid,
                            "kind": "callable",
                            "symbol": sym,
                            "kwarg_names": kw_names,
                            "positional_count": len(node.args),
                            "params_keys": None,
                            "payload": {},
                            "has_unresolved": False,
                            "is_pin_ctor": True,
                        }
                    )
                continue

            kw_names: list[str] = []
            payload: dict[str, tuple[Any, bool]] = {}
            has_unresolved = False
            params_keys: list[str] | None = None

            for kw in node.keywords:
                if kw.arg is None:
                    dyn_map, dyn_ok = _extract_dict_kv(kw.value, assignments, node.lineno)
                    kw_names.extend(dyn_map.keys())
                    payload.update(dyn_map)
                    if not dyn_ok:
                        has_unresolved = True
                else:
                    kw_names.append(kw.arg)
                    if kw.arg == "params" and isinstance(kw.value, ast.Dict):
                        p_map, p_ok = _extract_dict_kv(kw.value, assignments, node.lineno)
                        params_keys = sorted(p_map.keys())
                        payload.update(p_map)
                        if not p_ok:
                            has_unresolved = True
                    else:
                        payload[kw.arg] = _literal_or_placeholder(kw.value)

            cid = _next_call_id(f"call:{rel_file}:{node.lineno}:{node.col_offset}")
            probes.append(
                {
                    "call_id": cid,
                    "kind": "callable",
                    "symbol": sym,
                    "kwarg_names": kw_names,
                    "positional_count": len(node.args),
                    "params_keys": params_keys,
                    "payload": payload,
                    "has_unresolved": has_unresolved,
                    "is_pin_ctor": False,
                }
            )

    return probes, pin_checks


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
            concrete_payload[k] = val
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


def _validate_recorded_requests(
    recorded: list[dict[str, Any]],
    spec: ChangeSpec,
) -> list[ContractCheck]:
    delta = spec.contract_schema_delta
    if not recorded or delta is None:
        return []
    checks: list[ContractCheck] = []
    for idx, entry in enumerate(recorded):
        url = str(entry.get("url", ""))
        method = str(entry.get("method", "")).upper()
        if delta.path and delta.path not in url:
            continue
        if delta.http_method and delta.http_method.upper() != method:
            continue
        body = entry.get("body")
        cid = f"recorded_http:{idx}"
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
    """Run pytest inside the networkless Docker sandbox with patchwright_recorder active."""
    image = docker_sandbox.find_image()
    rec_plugin_dir = Path(__file__).resolve().parents[1] / "recorder_plugin"
    rec_out_dir = run_dir / "l3_recorder"
    rec_out_dir.mkdir(parents=True, exist_ok=True)
    rec_out_dir.chmod(0o777)
    host_jsonl = rec_out_dir / "recorded_http.jsonl"
    if host_jsonl.exists():
        host_jsonl.unlink()
    with tempfile.TemporaryDirectory(dir=run_dir) as tmp:
        log_dir = Path(tmp)
        docker_sandbox.run_tests(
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
    return read_recorded_requests(host_jsonl)


def run_l3(
    *,
    spec: ChangeSpec,
    plan: PatchPlan,
    patched_repo: Path,
    target_python: Path,
    recorded_requests: list[dict[str, Any]] | None = None,
    sandbox_live_runner: Callable[[ChangeSpec, Path], list[ContractCheck]] | None = None,
) -> L3Result:
    """
    Execute L3 verification:
      1. SDK inspect.signature + Unpack[TypedDict] validation inside target-venv
      2. OpenAPI request_body_schema validation via jsonschema
      3. Recorded HTTP payload validation (if captured)
      4. Optional live sandbox runner (off by default)
    """
    probes, pin_checks = _collect_patched_probes(patched_repo, spec, plan)
    checks: list[ContractCheck] = []
    uncovered: list[str] = []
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
            input=json.dumps(probes),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"L3 target-venv probe failed: {proc.stderr.strip()}")
        for row in json.loads(proc.stdout):
            probe_results_by_id[row["call_id"]] = row

    recorded = list(recorded_requests or [])
    rec_checks = _validate_recorded_requests(recorded, spec)
    checks.extend(rec_checks)

    for probe in probes:
        cid = probe["call_id"]
        if probe["kind"] == "attribute_exists":
            row = probe_results_by_id.get(cid)
            ok = bool(row and row["sig_ok"])
            detail = row["sig_detail"] if row else f"Missing probe result for {cid}"
            checks.append(ContractCheck(call_id=cid, method="sdk_signature", ok=ok, detail=detail))
            if not ok:
                uncovered.append(cid)
            continue

        row = probe_results_by_id.get(cid)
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
        if not probe.get("is_pin_ctor"):
            schema_check = _validate_payload_against_schema(cid, probe["payload"], spec)
            if schema_check is not None:
                checks.append(schema_check)

        # Coverage rule (Section 6.5 step 5):
        # - Every check that ran for cid must pass.
        # - If **kwargs (has_var_kw) is present, VAR_KEYWORD bind alone never counts:
        #   require typed_dict_params==True or openapi_request==True or recorded_http==True.
        call_failed = (
            not sig_ok
            or (td_ok is False)
            or (schema_check is not None and not schema_check.ok)
            or probe["has_unresolved"]
        )
        if row["has_var_kw"]:
            non_trivial_ok = (
                (td_ok is True)
                or (schema_check is not None and schema_check.ok)
                or any(rc.ok for rc in rec_checks)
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

    # Check if any planned call ID was never extracted post-patch cleanly
    covered_or_accounted = {p["call_id"] for p in probes} | {p["call_id"] for p in pin_checks}
    for planned_cid in plan.call_ids:
        if (
            planned_cid not in covered_or_accounted
            and planned_cid not in uncovered
            and len(covered_or_accounted) == 0
        ):
            uncovered.append(planned_cid)
            warnings.append(f"Call site {planned_cid} produced no post-patch L3 probe.")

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
