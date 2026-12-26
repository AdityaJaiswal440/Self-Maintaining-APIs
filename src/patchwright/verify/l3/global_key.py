"""Module-level SDK calls that break once the patch removes `stripe.api_key` (Section 6.5, L3).

`stripe.Customer.retrieve(id)` reads the key from the module. If the plan turns the assignment of
that key into a client, such a call has no key any more, whether or not the plan knows about it.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from patchwright.schemas import ChangeSpec, PatchPlan, RuleKind
from patchwright.verify.l3.arguments import dict_contents
from patchwright.verify.l3.scopes import FileScopes, Scope

# These work without a key, or are not requests at all.
_KEYLESS_NAMES = frozenset({
    "construct_event", "construct_from", "verify_header", "set_app_info",
    "convert_to_stripe_object", "class_url", "pydantic_function_tool",
})  # fmt: skip
_KEYLESS_PARTS = frozenset({
    "error", "types", "lib", "util", "http_client", "Webhook", "WebhookSignature",
})  # fmt: skip
_KEY_SETTINGS = frozenset({"api_key", "api_key_path"})
_CLASS_CHECKS = frozenset({"isinstance", "issubclass", "cast", "type"})


def removed_global_keys(spec: ChangeSpec, plan: PatchPlan) -> set[str]:
    """`{"stripe.api_key"}` if a planned site replaces the module-level key with a client."""
    rules = {
        rule.rule_id
        for rule in spec.deterministic_codemod_rule
        if rule.kind == RuleKind.GLOBAL_TO_CLIENT and rule.match_symbol.endswith(".api_key")
    }
    planned = set(plan.call_ids)
    return {
        site.symbol_path
        for site in plan.call_site_evidence
        if site.call_id in planned and rules & set(site.rule_ids)
    }


def sets_global_key(scopes: FileScopes, sdk: str) -> bool:
    """Whether the file sets `stripe.api_key` (or the like) anywhere, in any way we can see."""
    for node in ast.walk(scopes.tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if node.attr in _KEY_SETTINGS and _is_sdk_module(scopes, node.value, sdk):
                return True
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "setattr":
            name = node.args[1] if len(node.args) > 1 else None
            is_key = not isinstance(name, ast.Constant) or name.value in _KEY_SETTINGS
            if is_key and node.args and _is_sdk_module(scopes, node.args[0], sdk):
                return True
    return False


def global_key_values(scopes: FileScopes, sdk: str) -> list[ast.expr]:
    """What `<sdk>.api_key = <value>` assigns; the patch engine moves these into a client."""
    return [
        binding.value
        for target, binding in scopes.attribute_stores
        if binding.value is not None
        and target.attr == "api_key"
        and _is_sdk_module(scopes, target.value, sdk)
    ]


def lost_settings(scopes: FileScopes, sdk: str) -> list[ast.Attribute]:
    """`openai.organization = ...` or `stripe.api_version = ...`: a new client ignores them."""
    return [
        target
        for target, _ in scopes.attribute_stores
        if target.attr not in {*_KEY_SETTINGS, "log"} and _is_sdk_module(scopes, target.value, sdk)
    ]


def _is_sdk_module(scopes: FileScopes, node: ast.expr, sdk: str) -> bool:
    if _symbol(scopes, node, sdk) == sdk:
        return True
    resolved = scopes.resolve(node)  # `from app import openai`
    return resolved is not None and resolved.dotted.rpartition(".")[2] == sdk


def key_dependents(
    files: dict[str, FileScopes], keys: set[str]
) -> Iterator[tuple[str, ast.AST, str]]:
    """(file, node, reason) of everything that still needs one of the removed keys."""
    for key in sorted(keys):
        sdk = key.split(".")[0]
        for rel, scopes in files.items():
            for node in ast.walk(scopes.tree):
                if _needs_global_key(scopes, node, sdk, key):
                    yield rel, node, f"needs {key}, which the patch removes"


def _needs_global_key(scopes: FileScopes, node: ast.AST, sdk: str, key: str) -> bool:
    if isinstance(node, ast.ImportFrom):
        is_sdk = not node.level and (node.module or "").split(".")[0] == sdk
        return is_sdk and any(alias.name == "*" for alias in node.names)
    if isinstance(node, ast.Call):
        if _is_getattr_on(scopes, node, sdk) and not isinstance(node.args[1], ast.Constant):
            return True
        symbol = _symbol(scopes, node.func, sdk)
        return symbol is not None and _uses_key(symbol) and not _has_own_key(scopes, node, key)
    if not isinstance(node, ast.Attribute | ast.Name) or not isinstance(node.ctx, ast.Load):
        return False
    parent = scopes.parents.get(node)
    if isinstance(parent, ast.Attribute) or (isinstance(parent, ast.Call) and parent.func is node):
        return False
    symbol = _symbol(scopes, node, sdk)
    if symbol is None or not _uses_key(symbol):
        return False
    owner, _, name = symbol.rpartition(".")
    if name[0].islower():  # `retry(stripe.Customer.retrieve, id)`; `stripe.checkout` is a module
        return sdk == "openai" or owner.rpartition(".")[2][0].isupper()
    return _is_handed_on(scopes, node)


def _symbol(scopes: FileScopes, node: ast.expr, sdk: str) -> str | None:
    """Dotted name of a module-level SDK attribute, also if the name only may be the SDK."""
    if isinstance(node, ast.Attribute):
        resolved = scopes.resolve(node)
        if resolved is not None:
            is_ours = not resolved.is_instance and resolved.dotted.startswith(f"{sdk}.")
            return resolved.dotted if is_ours else None
        base = _symbol(scopes, node.value, sdk)
        return f"{base}.{node.attr}" if base else None
    if isinstance(node, ast.Call) and _is_getattr_on(scopes, node, sdk):
        name = node.args[1]
        base = _symbol(scopes, node.args[0], sdk)
        return f"{base}.{name.value}" if base and isinstance(name, ast.Constant) else None
    if not isinstance(node, ast.Name):
        return None
    resolved = scopes.resolve(node)
    if resolved is not None:
        is_ours = not resolved.is_instance and resolved.dotted.split(".")[0] == sdk
        return resolved.dotted if is_ours else None
    found = scopes.bindings_of(node)
    bindings = found[1] if found else []
    for binding in bindings:
        if binding.kind == "import" and binding.dotted.split(".")[0] == sdk:
            return binding.dotted
    # A parameter called `stripe` is most likely the module.
    return sdk if node.id == sdk and any(b.kind == "param" for b in bindings) else None


def _is_getattr_on(scopes: FileScopes, call: ast.Call, sdk: str) -> bool:
    return (
        isinstance(call.func, ast.Name)
        and call.func.id == "getattr"
        and len(call.args) >= 2
        and _symbol(scopes, call.args[0], sdk) is not None
    )


def _uses_key(symbol: str) -> bool:
    """Whether a module-level name sends requests. Unknown names are assumed to."""
    sdk, *parts = symbol.split(".")
    if not parts or parts[-1] in _KEYLESS_NAMES or _KEYLESS_PARTS & set(parts):
        return False
    if parts[-1].endswith(("Error", "Exception", "Warning", "Client")):
        return False
    if any(part.startswith("_") or part.isupper() for part in parts):
        return False
    if sdk == "openai":  # `openai.OpenAI()` and `openai.Timeout()` build things
        return len(parts) > 1
    is_setting = len(parts) == 1 and parts[0] in {"api_key", "api_version", "api_base", "log"}
    return not is_setting


def _has_own_key(scopes: FileScopes, call: ast.Call, key: str) -> bool:
    """`api_key=<something>` where it is certainly passed and is not the removed key or None."""
    value: ast.expr | None = None
    for keyword in call.keywords:
        if keyword.arg == "api_key":
            value = keyword.value
        elif keyword.arg is None:
            contents = dict_contents(scopes, keyword.value)
            if "api_key" in contents.items and "api_key" not in contents.maybe:
                value = contents.items["api_key"] if contents.complete else None
    if value is None or (isinstance(value, ast.Constant) and not value.value):
        return False
    return _may_be_none_or_removed(scopes, value, key) is False


def _may_be_none_or_removed(scopes: FileScopes, value: ast.expr, key: str) -> bool:
    """The value names the removed key, or a parameter or variable that is None by default."""
    if isinstance(value, ast.Attribute | ast.Name):
        resolved = scopes.resolve(value)
        if resolved is not None and resolved.dotted == key:
            return True
    if not isinstance(value, ast.Name) or (found := scopes.bindings_of(value)) is None:
        return False
    home, bindings = found
    if any(isinstance(b.value, ast.Constant) and not b.value.value for b in bindings):
        return True
    return bindings[0].kind == "param" and _default_is_none(home, value.id)


def _default_is_none(home: Scope, name: str) -> bool:
    args = home.node.args  # type: ignore[attr-defined]
    positional = [*args.posonlyargs, *args.args]
    first = len(positional) - len(args.defaults)
    defaults = dict(zip([a.arg for a in positional[first:]], args.defaults, strict=True))
    defaults.update(zip([a.arg for a in args.kwonlyargs], args.kw_defaults, strict=True))
    default = defaults.get(name)
    return isinstance(default, ast.Constant) and not default.value


def _is_handed_on(scopes: FileScopes, node: ast.expr) -> bool:
    """A resource class given to other code, which may call it: `fetch(stripe.Customer)`."""
    parent = scopes.parents.get(node)
    if isinstance(parent, ast.keyword):
        parent = scopes.parents.get(parent)
    if isinstance(parent, ast.Call):
        name = parent.func.attr if isinstance(parent.func, ast.Attribute) else ""
        return (getattr(parent.func, "id", "") or name) not in _CLASS_CHECKS
    if isinstance(parent, ast.Dict):
        return node in parent.values
    if isinstance(parent, ast.List | ast.Tuple):
        outer = scopes.parents.get(parent)
        is_check = isinstance(outer, ast.Subscript | ast.ExceptHandler) or (
            isinstance(outer, ast.Call) and getattr(outer.func, "id", "") in _CLASS_CHECKS
        )
        return not is_check
    return False
