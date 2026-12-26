"""Runs inside the target-venv, on its own. It imports the public SDK only, no customer code."""
# ruff: noqa: BLE001, S110, SIM115 - it must report every failure of an SDK import, never crash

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
        import stripe  # type: ignore[import-not-found]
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
