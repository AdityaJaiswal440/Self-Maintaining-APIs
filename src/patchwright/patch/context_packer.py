"""AST-sliced prompt context packer with priority pruning (Section 7.2)."""

from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from patchwright.llm.gateway import count_tokens
from patchwright.llm.scrub import is_denied_path, scrub_text
from patchwright.patch.diff_utils import split_lines_keepends
from patchwright.schemas.models import (
    AuthorizedSpan,
    CallSiteEvidence,
    ChangeSpec,
    PatchPlan,
    PatchRole,
)


@dataclass
class PackedContext:
    """Bounded, scrubbed prompt payload + remaining authorized spans."""

    system_prompt: str
    user_prompt: str
    active_spans: list[AuthorizedSpan] = field(default_factory=list)
    pruned_priorities: list[int] = field(default_factory=list)
    estimated_tokens: int = 0


def line_slice_text(file_text: str, start_line: int, end_line: int) -> str:
    """Return exact slice for 1-indexed inclusive [start_line..end_line]."""
    lines = split_lines_keepends(file_text)
    s = max(1, start_line) - 1
    e = min(len(lines), end_line)
    return "".join(lines[s:e])


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _enclosing_func_range(source: str, target_line: int) -> tuple[int, int]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        lines = source.splitlines()
        return max(1, target_line - 15), min(len(lines), target_line + 15)

    best: tuple[int, int] | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            if (
                node.lineno <= target_line <= end_ln
                and (best is None or (end_ln - node.lineno) < (best[1] - best[0]))
            ):
                best = (node.lineno, end_ln)
    if best is not None:
        return best
    lines = source.splitlines()
    return max(1, target_line - 15), min(len(lines), target_line + 15)


def _imports_slice(source: str) -> str:
    lines = source.splitlines()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "\n".join(lines[:20])
    import_lines: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            for ln in range(node.lineno, end_ln + 1):
                import_lines.append(f"{ln}: {lines[ln - 1]}")
    return "\n".join(import_lines)


def _numbered_slice(source: str, start_line: int, end_line: int) -> str:
    lines = source.splitlines()
    s = max(1, start_line)
    e = min(len(lines), end_line)
    return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(s, e + 1))


def pack_tier_b_context(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    plan: PatchPlan,
    residual_sites: list[CallSiteEvidence],
    failure_feedback: str = "",
    max_in_tokens: int = 24_000,
    model: str | None = None,
) -> PackedContext:
    """
    Pack AST-sliced context for Tier-B synthesis with 6-priority pruning (5 -> 4 -> 3).
    """
    root = repo_root.resolve()
    system_prompt = (
        "You are Patchwright Tier-B, a surgical Python API migration synthesizer.\n"
        "Emit ONLY valid StructuredEditList JSON. Each edit MUST:\n"
        "1. Reference an exact authorized (file, start_line, end_line, role).\n"
        "2. Copy the exact `old_text_sha256` provided for that span (or exact sub-span).\n"
        "3. Preserve behavior and produce syntactically valid Python without new OS/subprocess/network imports."
    )

    rule_summary = [
        {
            "rule_id": r.rule_id,
            "kind": r.kind.value,
            "match_symbol": r.match_symbol,
            "new_symbol": r.new_symbol,
            "kwarg_map": r.kwarg_map,
            "drop_kwargs": r.drop_kwargs,
            "preconditions": r.preconditions,
        }
        for r in spec.deterministic_codemod_rule
    ]
    delta = spec.contract_schema_delta
    schema_summary = (
        {
            "removed_request_params": delta.removed_request_params,
            "added_required_request_params": delta.added_required_request_params,
            "request_body_schema": delta.request_body_schema,
        }
        if delta is not None
        else {}
    )

    seen_wrappers: dict[str, str] = {}
    blocks_by_priority: dict[int, list[str]] = {1: [], 2: [], 3: [], 4: [], 5: [], 6: []}
    span_priorities: list[tuple[int, AuthorizedSpan]] = []

    file_cache: dict[str, str] = {}

    def _read(rel: str) -> str | None:
        if is_denied_path(rel):
            return None
        if rel not in file_cache:
            fpath = root / rel
            if not fpath.is_file():
                return None
            file_cache[rel] = fpath.read_text(encoding="utf-8", errors="replace")
        return file_cache[rel]

    allow_test_mocks = any(r.paired_test_rewrites for r in spec.deterministic_codemod_rule)
    for span in plan.authorized_spans:
        if is_denied_path(span.file):
            continue
        src = _read(span.file)
        if src is None:
            continue
        if span.role == PatchRole.TEST_MOCK and not allow_test_mocks:
            continue
        prio = 5 if span.role == PatchRole.TEST_MOCK else (4 if "dynamic" in span.source_reason else 1)
        span_priorities.append((prio, span))

    # Build Priority 1 & 2 & 3 blocks from residual sites
    seen_enclosing: set[tuple[str, int, int]] = set()
    seen_imports: set[str] = set()
    for site in residual_sites:
        src = _read(site.span.file)
        if src is None:
            continue
        s_fn, e_fn = _enclosing_func_range(src, site.span.start_line)
        key = (site.span.file, s_fn, e_fn)
        if key not in seen_enclosing:
            seen_enclosing.add(key)
            blocks_by_priority[1].append(
                f"### [P1] Enclosing Function {site.span.file}:{s_fn}-{e_fn} (call_id={site.call_id}, symbol={site.symbol_path})\n"
                f"```python\n{_numbered_slice(src, s_fn, e_fn)}\n```"
            )
        for wrapper in site.wrapper_chain:
            if ":" in wrapper:
                w_file, _, w_rest = wrapper.partition(":")
                w_sha = sha256_text(wrapper)[:12]
                if w_sha not in seen_wrappers:
                    seen_wrappers[w_sha] = wrapper
                    w_src = _read(w_file)
                    if w_src:
                        try:
                            w_line = int(w_rest.split("-", 1)[0])
                        except ValueError:
                            w_line = 1
                        ws, we = _enclosing_func_range(w_src, w_line)
                        blocks_by_priority[2].append(
                            f"### [P2] Wrapper ref:{w_sha} ({w_file}:{ws}-{we})\n"
                            f"```python\n{_numbered_slice(w_src, ws, we)}\n```"
                        )
        if site.span.file not in seen_imports:
            seen_imports.add(site.span.file)
            imp = _imports_slice(src)
            if imp:
                blocks_by_priority[3].append(
                    f"### [P3] Imports {site.span.file}\n```python\n{imp}\n```"
                )

    # Authorized spans with exact old_text_sha256
    for prio, span in span_priorities:
        src = _read(span.file)
        if src is None:
            continue
        exact = line_slice_text(src, span.start_line, span.end_line)
        digest = sha256_text(exact)
        snippet = _numbered_slice(src, span.start_line, span.end_line)
        blocks_by_priority[prio].append(
            f"### [AuthorizedSpan role={span.role.value} reason={span.source_reason}] "
            f"{span.file}:{span.start_line}-{span.end_line} old_text_sha256={digest}\n"
            f"```python\n{snippet}\n```"
        )

    blocks_by_priority[6].append(
        "### [P6] Spec & Schema Delta\n"
        f"spec_id={spec.spec_id} target_sdk={spec.target_sdk_range}\n"
        f"rules={json.dumps(rule_summary, indent=2)}\n"
        f"schema_delta={json.dumps(schema_summary, indent=2)}"
    )
    if failure_feedback.strip():
        blocks_by_priority[1].append(f"### [Repair Feedback]\n{failure_feedback.strip()}")

    # Prune in Section 7.2 order: 5 -> 4 -> 3
    dropped: set[int] = set()
    for candidate_drop in (None, 5, 4, 3):
        if candidate_drop is not None:
            dropped.add(candidate_drop)
        ordered_parts: list[str] = []
        for p in (6, 1, 2, 3, 4, 5):
            if p not in dropped:
                ordered_parts.extend(blocks_by_priority[p])
        raw_user = "\n\n".join(ordered_parts)
        scrubbed_user = scrub_text(raw_user).text
        est = count_tokens(system_prompt + "\n" + scrubbed_user, model)
        if est <= max_in_tokens or candidate_drop == 3:
            active_spans = [sp for pr, sp in span_priorities if pr not in dropped]
            return PackedContext(
                system_prompt=system_prompt,
                user_prompt=scrubbed_user,
                active_spans=active_spans,
                pruned_priorities=sorted(dropped),
                estimated_tokens=est,
            )

    # Unreachable fallback
    return PackedContext(system_prompt=system_prompt, user_prompt="", active_spans=[])
