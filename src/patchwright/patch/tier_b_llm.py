"""Tier-B LLM patch synthesis with 5 mandatory deterministic guardrails (Section 6.4/7.2)."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path

from patchwright.blast.classifier import TieBreakerFn
from patchwright.llm.gateway import LLMGateway
from patchwright.llm.scrub import is_denied_path
from patchwright.patch.context_packer import (
    line_slice_text,
    pack_tier_b_context,
    sha256_text,
)
from patchwright.patch.diff_utils import split_lines_keepends, unified_diff_git
from patchwright.schemas.models import (
    AuthorizedSpan,
    BlastRadiusAssessment,
    CallSiteEvidence,
    ChangeSpec,
    CrossBoundarySignal,
    FilePatch,
    PatchPlan,
    PatchRole,
    StructuredEdit,
    StructuredEditList,
)

_FORBIDDEN_NEW_IMPORTS = frozenset(
    {"os", "subprocess", "socket", "ctypes", "shutil", "requests", "httpx", "urllib", "aiohttp"}
)
_FORBIDDEN_NEW_CALLS = frozenset({"eval", "exec", "compile", "__import__"})


@dataclass(frozen=True)
class EditRejection:
    edit: StructuredEdit
    gate: str
    reason: str


def _imports_in_tree(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def _calls_in_tree(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names


def _apply_edits_to_text(original: str, edits: list[StructuredEdit]) -> str:
    lines = split_lines_keepends(original)
    # Apply from bottom to top so line indices remain stable.
    ordered = sorted(edits, key=lambda e: (e.start_line, e.end_line), reverse=True)
    for ed in ordered:
        replacement = ed.new_text
        if (
            replacement
            and not replacement.endswith(("\n", "\r\n"))
            and ed.end_line <= len(lines)
            and lines[ed.end_line - 1].endswith("\n")
        ):
            replacement += "\n"
        rep_lines = split_lines_keepends(replacement) if replacement else []
        lines[ed.start_line - 1 : ed.end_line] = rep_lines
    return "".join(lines)


def validate_structured_edits(
    *,
    repo_root: Path,
    edits: list[StructuredEdit],
    authorized_spans: list[AuthorizedSpan],
    rejected_dir: Path | None = None,
) -> tuple[list[StructuredEdit], list[EditRejection]]:
    """
    Validate StructuredEdit proposals against all 5 mandatory gates:
      1. old_text_sha256 exact match on [start_line..end_line]
      2. Non-overlapping line ranges per file
      3. Strict containment inside authorized_spans with matching PatchRole
      4. ast.parse succeeds post-edit
      5. AST security diff blocks newly introduced dangerous imports/calls
    """
    root = repo_root.resolve()
    accepted: list[StructuredEdit] = []
    rejected: list[EditRejection] = []

    by_file: dict[str, list[StructuredEdit]] = {}
    for ed in edits:
        by_file.setdefault(ed.file, []).append(ed)

    for rel, file_edits in by_file.items():
        if is_denied_path(rel):
            for ed in file_edits:
                rejected.append(EditRejection(ed, "gate3_denied_path", f"Denied path {rel}"))
            continue
        fpath = root / rel
        if not fpath.is_file():
            for ed in file_edits:
                rejected.append(EditRejection(ed, "gate1_missing_file", f"Missing file {rel}"))
            continue
        original_text = fpath.read_text(encoding="utf-8", errors="replace")

        # Gate 2: Check overlaps within this file
        sorted_edits = sorted(file_edits, key=lambda e: (e.start_line, e.end_line))
        non_overlapping: list[StructuredEdit] = []
        last_end = 0
        for ed in sorted_edits:
            if ed.start_line <= last_end:
                rejected.append(
                    EditRejection(
                        ed,
                        "gate2_overlap",
                        f"Overlapping range {ed.start_line}-{ed.end_line} after line {last_end}",
                    )
                )
                continue
            last_end = ed.end_line
            non_overlapping.append(ed)

        # Gate 1 & Gate 3 per edit
        candidate_edits: list[StructuredEdit] = []
        for ed in non_overlapping:
            span_ok = any(
                sp.file == ed.file
                and sp.role == ed.role
                and sp.start_line <= ed.start_line
                and ed.end_line <= sp.end_line
                for sp in authorized_spans
            )
            if not span_ok:
                rejected.append(
                    EditRejection(
                        ed,
                        "gate3_unauthorized_span",
                        f"{ed.file}:{ed.start_line}-{ed.end_line} role={ed.role.value} not authorized",
                    )
                )
                continue

            slice_txt = line_slice_text(original_text, ed.start_line, ed.end_line)
            actual_sha = sha256_text(slice_txt)
            if actual_sha != ed.old_text_sha256:
                rejected.append(
                    EditRejection(
                        ed,
                        "gate1_hash_mismatch",
                        f"Expected old_text_sha256={actual_sha}, got {ed.old_text_sha256}",
                    )
                )
                continue
            candidate_edits.append(ed)

        if not candidate_edits:
            continue

        # Gate 4 & Gate 5 on combined post-edit file
        after_text = _apply_edits_to_text(original_text, candidate_edits)
        try:
            after_tree = ast.parse(after_text)
        except SyntaxError as exc:
            for ed in candidate_edits:
                rejected.append(
                    EditRejection(ed, "gate4_syntax_error", f"Post-edit SyntaxError: {exc}")
                )
            continue

        try:
            before_tree = ast.parse(original_text)
            before_imports = _imports_in_tree(before_tree)
            before_calls = _calls_in_tree(before_tree)
        except SyntaxError:
            before_imports = set()
            before_calls = set()

        new_forbidden_imports = (_imports_in_tree(after_tree) - before_imports) & _FORBIDDEN_NEW_IMPORTS
        new_forbidden_calls = (_calls_in_tree(after_tree) - before_calls) & _FORBIDDEN_NEW_CALLS
        if new_forbidden_imports or new_forbidden_calls:
            for ed in candidate_edits:
                rejected.append(
                    EditRejection(
                        ed,
                        "gate5_security_diff",
                        f"Forbidden new imports={sorted(new_forbidden_imports)} calls={sorted(new_forbidden_calls)}",
                    )
                )
            continue

        accepted.extend(candidate_edits)

    if rejected and rejected_dir is not None:
        rejected_dir.mkdir(parents=True, exist_ok=True)
        out_path = rejected_dir / "rejected_edits.jsonl"
        with out_path.open("a", encoding="utf-8") as fh:
            for r in rejected:
                fh.write(
                    json.dumps(
                        {
                            "gate": r.gate,
                            "reason": r.reason,
                            "edit": r.edit.model_dump(mode="json"),
                        }
                    )
                    + "\n"
                )

    return accepted, rejected


def synthesize_tier_b_patches(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    plan: PatchPlan,
    residual_sites: list[CallSiteEvidence],
    gateway: LLMGateway,
    failure_feedback: str = "",
    rejected_dir: Path | None = None,
    temperature: float = 0.0,
    seed: int | None = 0,
) -> tuple[PatchPlan, list[EditRejection]]:
    """Run Tier-B LLM synthesis for residual sites / repair and merge accepted edits into PatchPlan."""
    if not plan.authorized_spans:
        return plan, []

    packed = pack_tier_b_context(
        repo_root=repo_root,
        spec=spec,
        plan=plan,
        residual_sites=residual_sites,
        failure_feedback=failure_feedback,
        max_in_tokens=gateway.config.max_in_tokens,
        model=gateway.config.model or None,
    )
    if not packed.active_spans:
        return plan, []

    proposed = gateway.structured(
        system=packed.system_prompt,
        user=packed.user_prompt,
        schema=StructuredEditList,
        max_in_tokens=gateway.config.max_in_tokens,
        max_out_tokens=4_000,
        temperature=temperature,
        seed=seed,
    )
    accepted, rejected = validate_structured_edits(
        repo_root=repo_root,
        edits=proposed.edits,
        authorized_spans=packed.active_spans,
        rejected_dir=rejected_dir,
    )
    if not accepted:
        return plan, rejected

    root = repo_root.resolve()
    new_patches = list(plan.patches)
    by_file_role: dict[tuple[str, PatchRole], list[StructuredEdit]] = {}
    for ed in accepted:
        by_file_role.setdefault((ed.file, ed.role), []).append(ed)

    for (rel, role), role_edits in sorted(by_file_role.items()):
        before_text = (root / rel).read_text(encoding="utf-8", errors="replace")
        after_text = _apply_edits_to_text(before_text, role_edits)
        hunk = unified_diff_git(rel, before_text, after_text)
        if not hunk:
            continue
        new_patches.append(
            FilePatch(
                file=rel,
                kind="structured_edit",
                rule_id="tier-b-llm",
                hunks=[hunk],
                edits=role_edits,
                role=role,
                tier="B_llm",
            )
        )

    updated_plan = plan.model_copy(
        update={
            "patches": new_patches,
            "token_budget_in": plan.token_budget_in + gateway.budget.tokens_in,
            "token_budget_out": plan.token_budget_out + gateway.budget.tokens_out,
        }
    )
    return updated_plan, rejected


def build_llm_tie_breaker(gateway: LLMGateway) -> TieBreakerFn:
    """Return a BlastRadiusAssessment tie-breaker backed by LLMGateway (Section 6.3)."""

    def _tie_break(
        spec: ChangeSpec,
        matched_sites: list[CallSiteEvidence],
        signals: list[CrossBoundarySignal],
    ) -> BlastRadiusAssessment | None:
        system = (
            "You classify whether a Python API migration is safe for an automated PR "
            "or must be downgraded to a Guided Issue. Emit BlastRadiusAssessment JSON with "
            "decided_by='llm_tiebreak' and an honest llm_confidence in [0.0, 1.0]."
        )
        user = json.dumps(
            {
                "spec_id": spec.spec_id,
                "summary": spec.title,
                "note": spec.blast_radius_hints.note,
                "sites": [
                    {
                        "call_id": s.call_id,
                        "file": s.span.file,
                        "line": s.span.start_line,
                        "symbol": s.symbol_path,
                        "confidence": s.confidence,
                        "dynamic": s.is_dynamic_kwargs,
                    }
                    for s in matched_sites
                ],
                "signals": [sig.model_dump(mode="json") for sig in signals],
            },
            indent=2,
        )
        return gateway.structured(
            system=system,
            user=user,
            schema=BlastRadiusAssessment,
            max_in_tokens=8_000,
            max_out_tokens=1_000,
        )

    return _tie_break
