"""Jinja2 template rendering for PR, Guided Issue, and Optional Digest bodies."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from patchwright.schemas import CallSiteEvidence, ChangeSpec, PatchPlan

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _jinja_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=select_autoescape(enabled_extensions=()),
        keep_trailing_newline=True,
    )


def render_pr_body(
    *,
    spec: ChangeSpec,
    plan: PatchPlan,
    run_id: str,
    idem_key: str,
    detected_version: str = "unknown",
    is_draft: bool = False,
    l1_ruff_status: str = "⚪ pending",
    l1_types_status: str = "⚪ pending",
    l1_legacy_status: str = "⚪ pending",
    l2_status: str = "⚪ pending (Phase 3)",
    l3_status: str = "⚪ pending (Phase 3)",
    eval_status: str = "NOT_APPLICABLE",
    skipped_items: list[str] | None = None,
) -> str:
    """Render the Section 6.7 Auto-PR / Draft PR markdown body.

    A nondeterministic spec is always a draft until its evals PASSED, whatever the caller says.
    """
    if spec.nondeterministic_behavior and eval_status != "PASSED":
        is_draft = True
        eval_status = "UNVERIFIED" if eval_status == "NOT_APPLICABLE" else eval_status
    env = _jinja_env()
    tpl = env.get_template("pr_body.md.j2")
    rows: list[dict[str, Any]] = [
        {
            "file": p.file,
            "role": p.role.value,
            "rule_id": p.rule_id or "-",
            "tier": p.tier,
        }
        for p in plan.patches
    ]
    return tpl.render(
        spec=spec,
        is_draft=is_draft,
        deps_bumped=any(p.rule_id == "bump-sdk-pin" for p in plan.patches),
        n_files=len({p.file for p in plan.patches}),
        n_calls=len(plan.call_ids),
        detected_version=detected_version,
        change_rows=rows,
        l1_ruff_status=l1_ruff_status,
        l1_types_status=l1_types_status,
        l1_legacy_status=l1_legacy_status,
        l2_status=l2_status,
        l3_status=l3_status,
        eval_status=eval_status,
        skipped_items=skipped_items or [f"call_id `{cid}` (residual)" for cid in plan.skipped_call_ids],
        run_id=run_id,
        idem_key=idem_key,
    )


def render_guided_issue_body(
    *,
    spec: ChangeSpec,
    reason: str,
    decided_by: str,
    call_sites: Sequence[CallSiteEvidence],
    coupled_surfaces: Sequence[str],
    idem_key: str,
    scaffold: str = "",
    evidence_signals: Sequence[str] | None = None,
) -> str:
    """Render the Section 6.7 Guided Issue markdown body."""
    env = _jinja_env()
    tpl = env.get_template("issue_body.md.j2")
    return tpl.render(
        spec=spec,
        reason=reason,
        decided_by=decided_by,
        call_sites=call_sites,
        coupled_surfaces=coupled_surfaces,
        idem_key=idem_key,
        scaffold=scaffold,
        evidence_signals=evidence_signals or [],
    )


def render_digest_issue_body(
    *,
    optional_specs: list[ChangeSpec],
    idem_key: str,
) -> str:
    """Render the opt-in optional_feature digest issue markdown body."""
    env = _jinja_env()
    tpl = env.get_template("digest_body.md.j2")
    return tpl.render(optional_specs=optional_specs, idem_key=idem_key)
