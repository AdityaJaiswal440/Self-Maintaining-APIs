"""Proactive multi-file sync for paired test mocks and assertions (FR-13, Section 6.4)."""

from __future__ import annotations

import ast
import difflib
from pathlib import Path

import libcst as cst

from patchwright.schemas import (
    AuthorizedSpan,
    ChangeSpec,
    CodemodRule,
    FilePatch,
    PatchPlan,
    PatchRole,
)

_MOCK_PATCH_TARGET_MAP: dict[str, str] = {
    "openai.ChatCompletion.create": "openai.resources.chat.completions.Completions.create",
    "stripe.Customer.create": "stripe.CustomerService.create",
    "stripe.Invoice.create": "stripe.Invoice.create",
    "stripe.PaymentIntent.create": "stripe.PaymentIntent.create",
}

_MOCK_ASSERTION_METHODS = frozenset({
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
})


def _is_test_file(rel_path: str) -> bool:
    p = Path(rel_path)
    return (
        p.name.startswith("test_")
        or p.name.endswith("_test.py")
        or "tests" in p.parts
    )


def find_paired_test_mock_spans(repo_root: Path, spec: ChangeSpec) -> list[AuthorizedSpan]:
    """Locate TEST_MOCK spans in test files eligible for reactive or proactive mock sync."""
    paired_rules = [r for r in spec.deterministic_codemod_rule if r.paired_test_rewrites]
    if not paired_rules:
        return []

    target_symbols = {r.match_symbol for r in paired_rules if r.match_symbol != r.new_symbol}
    kwarg_names = {k for r in paired_rules for k in r.kwarg_map}
    if not target_symbols and not kwarg_names:
        return []

    root = repo_root.resolve()
    spans: list[AuthorizedSpan] = []
    for py_file in sorted(root.rglob("*.py")):
        if any(part.startswith(".") or part in {"venv", "node_modules"} for part in py_file.parts):
            continue
        rel = py_file.relative_to(root).as_posix()
        if not _is_test_file(rel):
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except SyntaxError:
            continue

        matched_lines: list[tuple[int, int]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            hit = False
            # mock.patch("...") or monkeypatch target string
            if node.args and isinstance(node.args[0], ast.Constant):
                val = node.args[0].value
                if isinstance(val, str) and any(
                    val == sym or val.endswith(f".{sym}") for sym in target_symbols
                ):
                    hit = True
            # assert_called_with(old_kw=...) / call(old_kw=...)
            if (
                not hit
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _MOCK_ASSERTION_METHODS
                and any(kw.arg in kwarg_names for kw in node.keywords if kw.arg)
            ):
                hit = True
            if hit:
                end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
                matched_lines.append((max(1, node.lineno - 2), end_line + 2))

        for start, end in matched_lines:
            spans.append(
                AuthorizedSpan(
                    file=rel,
                    start_line=start,
                    end_line=end,
                    role=PatchRole.TEST_MOCK,
                    source_reason="paired_test_mock_window",
                )
            )
    return spans


def _is_patch_call(func: cst.BaseExpression) -> bool:
    if isinstance(func, cst.Name):
        return func.value == "patch"
    if isinstance(func, cst.Attribute):
        return func.attr.value == "patch"
    return False


class _PairedTestSyncTransformer(cst.CSTTransformer):
    """Rewrite paired mock.patch target paths and mock assertion kwargs deterministically."""

    def __init__(self, rules: list[CodemodRule]) -> None:
        self.rules = [r for r in rules if r.paired_test_rewrites]
        self.target_map: dict[str, str] = {
            r.match_symbol: _MOCK_PATCH_TARGET_MAP[r.match_symbol]
            for r in self.rules
            if r.match_symbol in _MOCK_PATCH_TARGET_MAP
        }
        self.kwarg_map: dict[str, str] = {}
        for r in self.rules:
            self.kwarg_map.update(r.kwarg_map)
        self.changed = False

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        args = list(updated_node.args)
        local_changed = False

        # 1. mock.patch("openai.ChatCompletion.create") -> new target path
        if _is_patch_call(updated_node.func) and args and isinstance(args[0].value, cst.SimpleString):
            val = args[0].value.evaluated_value
            if isinstance(val, str) and val in self.target_map:
                quote = "'" if args[0].value.value.startswith("'") else '"'
                args[0] = args[0].with_changes(
                    value=args[0].value.with_changes(value=f"{quote}{self.target_map[val]}{quote}")
                )
                local_changed = True

        # 2. assert_called_with(old_kw=...) -> assert_called_with(new_kw=...)
        if (
            isinstance(updated_node.func, cst.Attribute)
            and updated_node.func.attr.value in _MOCK_ASSERTION_METHODS
            and self.kwarg_map
        ):
            for idx, arg in enumerate(args):
                if arg.keyword is not None and arg.keyword.value in self.kwarg_map:
                    args[idx] = arg.with_changes(
                        keyword=cst.Name(self.kwarg_map[arg.keyword.value])
                    )
                    local_changed = True

        if local_changed:
            self.changed = True
            return updated_node.with_changes(args=tuple(args))
        return updated_node


def apply_proactive_test_sync(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    plan: PatchPlan,
) -> PatchPlan:
    """
    Synchronize paired test mocks/assertions for rules with paired_test_rewrites=True.

    Returns an enriched PatchPlan appending FilePatch(role=TEST_MOCK) entries.
    """
    paired_rules = [r for r in spec.deterministic_codemod_rule if r.paired_test_rewrites]
    if not paired_rules or not plan.patches:
        return plan

    root = repo_root.resolve()
    existing_patch_files = {p.file for p in plan.patches}
    extra_patches: list[FilePatch] = []

    for py_file in sorted(root.rglob("*.py")):
        if any(part.startswith(".") or part in {"venv", "node_modules"} for part in py_file.parts):
            continue
        rel = py_file.relative_to(root).as_posix()
        if not _is_test_file(rel) or rel in existing_patch_files:
            continue
        original = py_file.read_text(encoding="utf-8")
        try:
            module = cst.parse_module(original)
        except cst.ParserSyntaxError:
            continue

        tx = _PairedTestSyncTransformer(paired_rules)
        updated = module.visit(tx)
        if not tx.changed or updated.code == original:
            continue

        ast.parse(updated.code)
        diff = "".join(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                updated.code.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
        extra_patches.append(
            FilePatch(
                file=rel,
                kind="libcst_transform",
                rule_id=",".join(r.rule_id for r in paired_rules),
                hunks=[diff],
                role=PatchRole.TEST_MOCK,
                tier="A_deterministic",
            )
        )

    if not extra_patches:
        return plan
    return plan.model_copy(update={"patches": [*plan.patches, *extra_patches]})
