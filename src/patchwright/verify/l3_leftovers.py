"""Find old usage covered by a spec that is still in the patched repo (Section 6.5, L3).

L3 can only check calls that discovery put in the plan. This scan does not trust that list: it
looks through every non-test file for usage the spec says must be migrated, including async
variants. When a call may still use the old form but that cannot be ruled out, it is reported.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass

from patchwright.discovery.python_adapter import _pin_value_is_affected
from patchwright.schemas import ChangeSpec, CodemodRule, RuleKind
from patchwright.verify.l3_scopes import FileScopes

_CLIENTS = ("openai.OpenAI.", "stripe.StripeClient.")


@dataclass(frozen=True, order=True)
class Leftover:
    file: str
    line: int
    detail: str


def find_leftovers(
    files: dict[str, FileScopes], spec: ChangeSpec, planned: set[ast.AST]
) -> list[Leftover]:
    """Old usage in `files`. `planned` holds the nodes L3 already checks as planned call sites."""
    found: dict[tuple[str, int], Leftover] = {}
    scan = _Scan(files, spec, planned)
    for rel, scopes in files.items():
        for node in ast.walk(scopes.tree):
            for reason in scan.reasons(scopes, node):
                line = getattr(node, "lineno", 1)
                code = " ".join(ast.unparse(node).split())[:100]
                found.setdefault((rel, line), Leftover(rel, line, f"{reason}: `{code}`"))
    return sorted(found.values())


def _variants(symbol: str) -> set[str]:
    """The symbol itself and its async forms."""
    parent, _, name = symbol.rpartition(".")
    forms = {symbol, f"{parent}.a{name}", f"{symbol}_async"}
    return forms | {form.replace("openai.OpenAI.", "openai.AsyncOpenAI.") for form in forms}


class _Scan:
    def __init__(
        self, files: dict[str, FileScopes], spec: ChangeSpec, planned: set[ast.AST]
    ) -> None:
        self.spec = spec
        self.planned = planned
        self.rules = [
            (rule, _variants(rule.match_symbol)) for rule in spec.deterministic_codemod_rule
        ]
        self.local_modules = {part for rel in files for part in rel.removesuffix(".py").split("/")}
        retired = {
            old
            for rule, _ in self.rules
            if rule.kind == RuleKind.REPLACE_LITERAL
            for old in rule.kwarg_map
        }
        self.retired_still_written = sorted(
            f"{node.value!r} is still at {rel}:{node.lineno}"
            for rel, scopes in files.items()
            for node in ast.walk(scopes.tree)
            if isinstance(node, ast.Constant) and node.value in retired
        )

    def reasons(self, scopes: FileScopes, node: ast.AST) -> Iterator[str]:
        for rule, forms in self.rules:
            if rule.kind in {
                RuleKind.RENAME_ATTR_PATH,
                RuleKind.GLOBAL_TO_CLIENT,
                RuleKind.RENAME_IMPORT,
            }:
                yield from self._removed_symbol(scopes, node, rule, forms)
            elif rule.kind == RuleKind.REPLACE_API_VERSION_PIN:
                yield from self._old_pin(scopes, node, rule)
            elif isinstance(node, ast.Call):
                called = self._covered_call(scopes, node, rule, forms)
                if called and rule.kind == RuleKind.RENAME_KWARG:
                    yield from self._old_parameter(scopes, node, rule)
                elif called and rule.kind == RuleKind.REPLACE_LITERAL:
                    yield from self._retired_value(scopes, node, rule)

    # ---------- which calls does a rule cover ----------
    def _symbol(self, scopes: FileScopes, node: ast.expr) -> str | None:
        """Like `scopes.resolve`, but also sees through `getattr(sdk, "Name")`."""
        if isinstance(node, ast.Attribute):
            base = self._symbol(scopes, node.value)
            if base:
                return f"{base}.{node.attr}"
        elif _is_getattr(node):
            base = self._symbol(scopes, node.args[0])
            return f"{base}.{node.args[1].value}" if base else None
        resolved = scopes.resolve(node)
        return resolved.dotted if resolved else None

    def _covered_call(
        self, scopes: FileScopes, node: ast.Call, rule: CodemodRule, forms: set[str]
    ) -> bool:
        # `partial(client.chat.completions.create, max_tokens=5)` counts as a call too.
        return any(
            self._reaches(scopes, target, rule, forms) for target in (node.func, *node.args[:1])
        )

    def _reaches(
        self, scopes: FileScopes, func: ast.expr, rule: CodemodRule, forms: set[str]
    ) -> bool:
        symbol = self._symbol(scopes, func)
        if symbol in forms:
            return True
        client = next((c for c in _CLIENTS if rule.match_symbol.startswith(c)), None)
        if client is None:
            return False
        # `something.chat.completions.create`: covered unless `something` is known to be other code.
        tail = rule.match_symbol.removeprefix(client).split(".")
        receiver: ast.expr = func
        for name in reversed(tail):
            if not isinstance(receiver, ast.Attribute) or receiver.attr != name:
                return False
            receiver = receiver.value
        if symbol:
            return self._may_be_ours(symbol)
        return not self._made_by_other_package(scopes, receiver)

    def _may_be_ours(self, dotted: str) -> bool:
        top = dotted.split(".")[0]
        return not top or top == self.spec.sdk_package or top in self.local_modules

    def _made_by_other_package(self, scopes: FileScopes, receiver: ast.expr) -> bool:
        values = [receiver] if isinstance(receiver, ast.Call) else []
        origins = scopes.origins(receiver)
        if any(binding.value is None for binding in origins):
            return False
        values += [binding.value for binding in origins if binding.value is not None]
        for value in values:
            maker = scopes.resolve(value.func) if isinstance(value, ast.Call) else None
            if maker is None or self._may_be_ours(maker.dotted):
                return False
        return bool(values)

    # ---------- old forms ----------
    def _removed_symbol(
        self, scopes: FileScopes, node: ast.AST, rule: CodemodRule, forms: set[str]
    ) -> Iterator[str]:
        if isinstance(node, ast.ImportFrom):
            names = {f"{node.module}.{alias.name}" for alias in node.names}
            if names & forms:
                yield f"{rule.match_symbol} is still imported"
        elif isinstance(node, ast.Name | ast.Attribute) or _is_getattr(node):
            symbol = self._symbol(scopes, node)
            if symbol in forms:
                yield f"{symbol} is still used"

    def _old_parameter(
        self, scopes: FileScopes, node: ast.Call, rule: CodemodRule
    ) -> Iterator[str]:
        arguments, complete = _arguments(scopes, node)
        old = sorted(arguments.keys() & (rule.kwarg_map.keys() | set(rule.drop_kwargs)))
        if old:
            yield f"old parameter {old[0]!r} is still passed"
        elif not complete and node not in self.planned:
            names = ", ".join(rule.kwarg_map or rule.drop_kwargs)
            yield f"cannot tell if old parameter {names} is passed"

    def _retired_value(
        self, scopes: FileScopes, node: ast.Call, rule: CodemodRule
    ) -> Iterator[str]:
        arguments, complete = _arguments(scopes, node)
        known = complete
        for value in arguments.values():
            constants, all_known = _constants(scopes, value)
            if old := sorted(constants & rule.kwarg_map.keys()):
                yield f"retired value {old[0]!r} is still passed"
                return
            known = known and (all_known or value is not arguments.get("model"))
        if not known and node not in self.planned and self.retired_still_written:
            yield f"cannot tell which model is passed, and {self.retired_still_written[0]}"

    def _old_pin(self, scopes: FileScopes, node: ast.AST, rule: CodemodRule) -> Iterator[str]:
        pins: list[tuple[ast.AST, ast.expr]] = []
        if isinstance(node, ast.Assign):
            for target in node.targets:
                symbol = self._symbol(scopes, target)
                if symbol and symbol.lower() == rule.match_symbol.lower():
                    pins.append((node, node.value))
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                name = key.value if isinstance(key, ast.Constant) else None
                if isinstance(name, str) and name.lower() == rule.match_symbol.lower():
                    pins.append((key, value))
        elif isinstance(node, ast.Call):
            symbol = self._symbol(scopes, node.func) or ""
            pins += [
                (node, keyword.value)
                for keyword in node.keywords
                if keyword.arg == "stripe_version" and symbol.startswith("stripe.")
            ]
        for place, value in pins:
            constants, known = _constants(scopes, value)
            if any(_pin_value_is_affected(str(c), self.spec, rule) for c in constants):
                yield "old API version pin is still set"
            elif not known and place not in self.planned:
                yield "cannot tell which API version is pinned"


def _is_getattr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
    )


def _arguments(scopes: FileScopes, call: ast.Call) -> tuple[dict[str, ast.expr], bool]:
    """Keyword arguments including `**extras`, and whether that is certainly all of them."""
    arguments: dict[str, ast.expr] = {}
    complete = True
    for keyword in call.keywords:
        if keyword.arg is not None:
            arguments[keyword.arg] = keyword.value
            continue
        extra, known = _dict_items(scopes, keyword.value)
        arguments.update(extra)
        complete = complete and known
    return arguments, complete


def _dict_items(
    scopes: FileScopes, node: ast.expr, depth: int = 0
) -> tuple[dict[str, ast.expr], bool]:
    """Items a dict expression may hold, and whether that is certainly all of them."""
    items: dict[str, ast.expr] = {}
    if isinstance(node, ast.Dict):
        complete = True
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                extra, known = _dict_items(scopes, value, depth + 1)
                items.update(extra)
                complete = complete and known
            elif isinstance(key, ast.Constant):
                items[str(key.value)] = value
            else:
                complete = False
        return items, complete
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        items, complete = _arguments(scopes, node)
        return items, complete and not node.args
    if not isinstance(node, ast.Name) or depth > 4:
        return items, False
    found = scopes.bindings_of(node)
    complete = found is not None
    for binding in found[1] if found else []:
        if binding.value is None:
            complete = False
            continue
        extra, known = _dict_items(scopes, binding.value, depth + 1)
        items.update(extra)
        complete = complete and known
    # `extras["max_tokens"] = 5` and `extras.update(...)` add items after the dict is created.
    for other in ast.walk(scopes.tree):
        if not isinstance(other, ast.Name) or other.id != node.id or other is node:
            continue
        same = scopes.bindings_of(other)
        parent = scopes.parents.get(other)
        if found is None or same is None or same[0] is not found[0]:
            continue
        if isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Store):
            owner = scopes.parents.get(parent)
            if isinstance(parent.slice, ast.Constant) and isinstance(owner, ast.Assign):
                items[str(parent.slice.value)] = owner.value
            else:
                complete = False
        elif isinstance(parent, ast.Attribute) and parent.attr in {"update", "setdefault"}:
            complete = False
    return items, complete


def _constants(scopes: FileScopes, node: ast.expr, depth: int = 0) -> tuple[set[str], bool]:
    """String values an expression may have, and whether those are certainly all of them."""
    if isinstance(node, ast.Constant):
        return ({node.value} if isinstance(node.value, str) else set()), True
    if isinstance(node, ast.IfExp | ast.BoolOp):
        parts = [node.body, node.orelse] if isinstance(node, ast.IfExp) else node.values
    elif isinstance(node, ast.Name | ast.Attribute) and depth < 5:
        origins = scopes.origins(node)
        parts = [binding.value for binding in origins if binding.value is not None]
        if len(parts) != len(origins) or not origins:
            return set().union(*(_constants(scopes, p, depth + 1)[0] for p in parts)), False
    else:
        return set(), False
    results = [_constants(scopes, part, depth + 1) for part in parts]
    return set().union(*(values for values, _ in results)), all(known for _, known in results)
