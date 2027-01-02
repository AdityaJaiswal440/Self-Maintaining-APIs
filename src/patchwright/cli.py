"""Typer CLI entrypoint for Patchwright."""

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Annotated, TypedDict

import typer

from patchwright import __version__
from patchwright.blast import build_migration_scaffold, classify_blast_radius
from patchwright.delivery import (
    GitDeliveryError,
    GitHubDeliveryClient,
    apply_patch_plan,
    commit_patch_plan,
    compute_idempotency_key,
    parse_github_repo_slug,
    render_digest_issue_body,
    render_guided_issue_body,
    render_pr_body,
    worktree_diff,
    worktree_session,
)
from patchwright.discovery import PythonAdapter
from patchwright.llm import LLMBudgetExhausted, LLMConfig, LLMGateway
from patchwright.orchestrator import PatchwrightError, RunOrchestrator, ensure_clean_git_repo
from patchwright.patch import (
    apply_proactive_test_sync,
    build_llm_tie_breaker,
    build_tier_a_patch_plan,
    synthesize_tier_b_patches,
    update_dependency_manifests,
    verify_dependency_manifests,
)
from patchwright.registry.compiler import build_registry, draft_rule
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import (
    BlastClass,
    ChangeSpec,
    EvalHookResult,
    FilePatch,
    MigrationResult,
    PatchPlan,
    PatchRole,
    PipelineState,
    Severity,
)
from patchwright.scoping.evaluator import (
    ApplicabilityStatus,
    ScopingDecision,
    build_repo_snapshot,
    evaluate_applicability,
)
from patchwright.verify.env_prep import EnvPrepError, prepare_environments
from patchwright.verify.eval_hook import run_eval_hook
from patchwright.verify.l1_static import check_ruff, legacy_symbol_findings, make_result, run_l1
from patchwright.verify.l2 import run_l2
from patchwright.verify.l3 import (
    RecorderError,
    build_live_sandbox_runner,
    build_verification_report,
    leftover_checks,
    run_l3,
    run_recorded_http_in_sandbox,
)
from patchwright.verify.stale_mock import make_test_patch

app = typer.Typer(
    name="patchwright",
    help="Self-maintaining API migrations for Python repositories.",
    no_args_is_help=True,
)
registry_app = typer.Typer(help="Compile, draft, and inspect ChangeSpec registry bundles.")
bench_app = typer.Typer(help="Run offline benchmarks and local-model selection.")

app.add_typer(registry_app, name="registry")
app.add_typer(bench_app, name="bench")


EVALS_FILE = ".patchwright/evals.yaml"


class _SpecRunOutcome(TypedDict):
    status: str
    exit_code: int
EVALS_NOT_RUN = (
    f"`{EVALS_FILE}` exists, but its evals were not run, because Patchwright cannot run evals yet. "
    "Run them with the old and the new model before you change it"
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"patchwright {__version__}")
        raise typer.Exit(code=0)


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Print Patchwright version and exit.",
        ),
    ] = False,
) -> None:
    """Patchwright CLI."""


@app.command()
def run(
    repo: Annotated[
        Path, typer.Option("--repo", help="Path to target git repository.")
    ] = Path("."),
    registry: Annotated[
        str, typer.Option("--registry", help="Registry index path or URL.")
    ] = "registry/index.json",
    specs: Annotated[str, typer.Option("--specs", help="Comma-separated ChangeSpec IDs.")] = "",
    include_optional: Annotated[
        bool,
        typer.Option("--include-optional", help="Emit digest issue for optional_feature specs."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run", help="Render PR/Issue artifacts locally without GitHub API calls."
        ),
    ] = False,
    airgap: Annotated[
        bool,
        typer.Option("--airgap", help="Enforce air-gapped local LLM and offline package policy."),
    ] = False,
    strict: Annotated[
        bool, typer.Option("--strict", help="Require signed ChangeSpec bundles.")
    ] = False,
    public_key: Annotated[
        Path | None, typer.Option("--public-key", help="Optional Ed25519 PEM public key.")
    ] = None,
    runs_dir: Annotated[
        Path, typer.Option("--runs-dir", help="Directory for immutable run artifacts.")
    ] = Path("runs"),
    full_verify: Annotated[
        bool,
        typer.Option(
            "--full-verify",
            help="Run full L1 + L2 Docker sandbox + L3 contract verification inside dual venvs.",
        ),
    ] = False,
    bump_deps: Annotated[
        bool,
        typer.Option(
            "--bump-deps/--no-bump-deps",
            help="Update outdated SDK version pins in requirements*.txt and pyproject.toml.",
        ),
    ] = True,
    repo_slug: Annotated[
        str,
        typer.Option("--repo-slug", help="GitHub owner/repo slug (inferred from origin if omitted)."),
    ] = "",
    base_branch: Annotated[
        str,
        typer.Option("--base-branch", help="Target PR base branch (defaults to checked-out branch)."),
    ] = "",
    stripe_test_key: Annotated[
        str,
        typer.Option(
            "--stripe-test-key",
            help="Opt-in Stripe test-mode key (sk_test_...) for isolated live L3 probe.",
        ),
    ] = "",
    openai_dry_run: Annotated[
        bool,
        typer.Option(
            "--openai-dry-run",
            help="Opt-in 1-token OpenAI live L3 probe using OPENAI_DRY_RUN_KEY.",
        ),
    ] = False,
) -> None:
    """Execute the Patchwright migration pipeline."""
    orch = RunOrchestrator(runs_root=runs_dir)
    openai_dry_key = os.environ.get("OPENAI_DRY_RUN_KEY", "").strip() if openai_dry_run else ""
    try:
        head_sha, checked_out_branch = ensure_clean_git_repo(repo)
        target_base_branch = base_branch.strip() or checked_out_branch
        gh_client = None if dry_run else _create_github_client(repo, repo_slug.strip() or None)
        if stripe_test_key:
            from patchwright.verify.l3 import validate_stripe_test_key

            validate_stripe_test_key(stripe_test_key)
        if openai_dry_run and not openai_dry_key:
            raise PatchwrightError("--openai-dry-run requires OPENAI_DRY_RUN_KEY in environment.")
        spec_ids = [s.strip() for s in specs.split(",") if s.strip()] or None
        pub_bytes = public_key.read_bytes() if public_key else None
        loaded_specs = load_specs_from_registry(
            registry, spec_ids=spec_ids, public_key_pem=pub_bytes, strict=strict
        )
    except (PatchwrightError, ValueError) as exc:
        orch.abort_fail_closed(str(exc))
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        code = exc.exit_code if isinstance(exc, PatchwrightError) else 1
        raise typer.Exit(code=code) from exc

    effective_full_verify = full_verify or (not dry_run)

    orch.transition(
        PipelineState.CHANGESPEC_LOADED,
        reason="specs_verified",
        metadata={"spec_ids": [s.spec_id for s in loaded_specs], "airgap": airgap},
    )

    snapshot = build_repo_snapshot(repo, repo_sha=head_sha)
    optional_applicable = []
    mandatory_specs = []
    for sp in loaded_specs:
        dec = evaluate_applicability(snapshot, sp)
        if sp.severity == Severity.OPTIONAL_FEATURE:
            if dec.status != ApplicabilityStatus.SKIP_NOT_APPLICABLE:
                optional_applicable.append(sp)
        elif dec.status != ApplicabilityStatus.SKIP_NOT_APPLICABLE:
            mandatory_specs.append((sp, dec))

    if include_optional and optional_applicable:
        idem_opt = compute_idempotency_key(repo_sha=head_sha, spec=optional_applicable[0])
        digest_md = render_digest_issue_body(
            optional_specs=optional_applicable, idem_key=idem_opt
        )
        orch.write_artifact("digest_body.md", digest_md)
        if gh_client is not None:
            digest_outcome = gh_client.deliver_digest_issue(
                title="patchwright: optional updates",
                body=digest_md,
                idem_key=idem_opt,
            )
            orch.write_artifact("digest_delivery.json", digest_outcome.model_dump(mode="json"))
        if not mandatory_specs:
            orch.transition(PipelineState.DIGEST_ISSUE, reason="optional_digest_only")
            orch.emit_report(status="DIGEST_ISSUE", summary="Rendered optional feature digest")
            typer.echo(f"Digest written to {orch.run_dir / 'digest_body.md'}")
            return

    if not mandatory_specs:
        orch.transition(PipelineState.VERSION_SCOPED, reason="all_specs_outside_range")
        orch.transition(PipelineState.SKIPPED_NOT_APPLICABLE, reason="no_applicable_specs")
        orch.emit_report(status="SKIPPED_NOT_APPLICABLE", summary="No applicable specs")
        typer.echo(f"Skipped (no applicable specs). Run artifacts: {orch.run_dir}")
        return

    orch.transition(PipelineState.VERSION_SCOPED, reason="applicable_specs_found")
    adapter = PythonAdapter()

    if len(mandatory_specs) == 1:
        spec, decision = mandatory_specs[0]
        outcome = _execute_single_spec(
            orch=orch,
            repo=repo,
            head_sha=head_sha,
            target_base_branch=target_base_branch,
            spec=spec,
            decision=decision,
            adapter=adapter,
            full_verify=effective_full_verify,
            bump_deps=bump_deps,
            gh_client=gh_client,
            stripe_test_key=stripe_test_key or None,
            openai_dry_run_key=openai_dry_key or None,
        )
        if outcome["exit_code"] != 0:
            raise typer.Exit(code=outcome["exit_code"])
        return

    # Multiple applicable mandatory specs: run each in isolation and summarize cleanly.
    spec_outcomes: list[dict[str, object]] = []
    any_nonzero = False
    for spec, decision in mandatory_specs:
        sub_orch = RunOrchestrator(runs_root=orch.run_dir / "specs", run_id=spec.spec_id)
        sub_orch.transition(
            PipelineState.CHANGESPEC_LOADED,
            reason="specs_verified",
            metadata={"spec_ids": [spec.spec_id], "airgap": airgap},
        )
        sub_orch.transition(PipelineState.VERSION_SCOPED, reason="applicable_specs_found")
        outcome = _execute_single_spec(
            orch=sub_orch,
            repo=repo,
            head_sha=head_sha,
            target_base_branch=target_base_branch,
            spec=spec,
            decision=decision,
            adapter=adapter,
            full_verify=effective_full_verify,
            bump_deps=bump_deps,
            gh_client=gh_client,
            stripe_test_key=stripe_test_key or None,
            openai_dry_run_key=openai_dry_key or None,
        )
        spec_outcomes.append(
            {
                "spec_id": spec.spec_id,
                "status": outcome["status"],
                "exit_code": outcome["exit_code"],
                "run_dir": str(sub_orch.run_dir),
            }
        )
        if outcome["exit_code"] != 0:
            any_nonzero = True

    orch.write_artifact("specs_summary.json", spec_outcomes)
    summary_lines = "\n".join(
        f"- `{row['spec_id']}`: {row['status']} ({row['run_dir']})" for row in spec_outcomes
    )
    orch.emit_report(
        status="MULTI_SPEC_COMPLETE",
        summary=f"Executed {len(spec_outcomes)} applicable specs.",
        details=summary_lines,
    )
    typer.echo(
        f"Multi-spec run complete ({len(spec_outcomes)} specs). Run artifacts: {orch.run_dir}"
    )
    if any_nonzero:
        raise typer.Exit(code=1)


def _execute_single_spec(
    *,
    orch: RunOrchestrator,
    repo: Path,
    head_sha: str,
    target_base_branch: str,
    spec: ChangeSpec,
    decision: ScopingDecision,
    adapter: PythonAdapter,
    full_verify: bool,
    bump_deps: bool,
    gh_client: GitHubDeliveryClient | None = None,
    stripe_test_key: str | None = None,
    openai_dry_run_key: str | None = None,
) -> _SpecRunOutcome:
    """Execute discovery, blast-radius gating, patch synthesis, and verification for one spec."""
    orch.write_artifact("spec.json", spec.model_dump(mode="json"))
    orch.write_artifact(
        "run_meta.json",
        {
            "repo": str(repo.resolve()),
            "base_sha": head_sha,
            "base_branch": target_base_branch,
            "spec_id": spec.spec_id,
        },
    )
    discovery = adapter.discover(repo, [spec])
    orch.write_artifact("callsites.json", discovery.model_dump(mode="json"))

    spec_rule_ids = {r.rule_id for r in spec.deterministic_codemod_rule}
    matched_sites = [c for c in discovery.call_sites if set(c.rule_ids) & spec_rule_ids]
    orch.transition(
        PipelineState.CALLSITES_DISCOVERED,
        reason="discovery_complete",
        metadata={"count": len(matched_sites)},
    )

    if not matched_sites:
        orch.transition(PipelineState.SKIPPED_NOT_APPLICABLE, reason="0_affected_callsites")
        orch.emit_report(status="SKIPPED_NOT_APPLICABLE", summary="0 affected call sites")
        typer.echo(f"Skipped (0 affected call sites). Run artifacts: {orch.run_dir}")
        return {"status": "SKIPPED_NOT_APPLICABLE", "exit_code": 0}

    gateway = _optional_llm_gateway(orch.run_dir)
    assessment = classify_blast_radius(
        repo_root=repo,
        spec=spec,
        discovery=discovery,
        scoping_decision=decision,
        tie_breaker=build_llm_tie_breaker(gateway) if gateway is not None else None,
    )
    orch.write_artifact("blast_radius.json", assessment.model_dump(mode="json"))
    orch.transition(
        PipelineState.BLAST_RADIUS_EVALUATED,
        reason=f"verdict={assessment.verdict.value}",
        metadata={"decided_by": assessment.decided_by, "signals": len(assessment.signals)},
    )

    if assessment.verdict == BlastClass.SKIP_NOT_APPLICABLE:
        orch.transition(PipelineState.SKIPPED_NOT_APPLICABLE, reason="blast_skip_not_applicable")
        orch.emit_report(status="SKIPPED_NOT_APPLICABLE", summary=assessment.rationale)
        typer.echo(f"Skipped. Run artifacts: {orch.run_dir}")
        return {"status": "SKIPPED_NOT_APPLICABLE", "exit_code": 0}

    reasons, decided_by = [], "eval_hook"
    if assessment.verdict == BlastClass.GUIDED_ISSUE_ONLY:
        reasons, decided_by = [assessment.rationale], assessment.decided_by

    eval_hook = eval_hook_for(spec, repo_root=repo, gateway=gateway)
    # Checked on disk, because .patchwright/ is often ignored by git.
    if spec.nondeterministic_behavior and (repo / EVALS_FILE).is_file():
        if eval_hook.status == "REGRESSION":
            reasons.append(eval_hook.notes or "Behavioral eval regression detected.")
        elif eval_hook.status == "UNVERIFIED":
            reasons.append(eval_hook.notes or EVALS_NOT_RUN)

    if reasons:
        reason = " ".join(reasons)
        orch.transition(PipelineState.GUIDED_ISSUE, reason=reason)
        idem = compute_idempotency_key(repo_sha=head_sha, spec=spec, config={"dry_run": gh_client is None})
        issue_md = render_guided_issue_body(
            spec=spec,
            reason=reason,
            decided_by=decided_by,
            call_sites=matched_sites,
            coupled_surfaces=spec.blast_radius_hints.coupled_surfaces,
            idem_key=idem,
            scaffold=build_migration_scaffold(spec),
            evidence_signals=[
                f"[{s.kind}] {s.file or '-'}:{s.line or '-'} — {s.evidence}"
                for s in assessment.signals
            ],
        )
        orch.write_artifact("issue_body.md", issue_md)
        if gh_client is not None:
            _deliver_issue_safely(
                orch=orch,
                gh_client=gh_client,
                spec=spec,
                issue_md=issue_md,
                idem=idem,
            )
        orch.emit_report(
            status="GUIDED_ISSUE",
            summary=f"Auto-PR suppressed ({decided_by}); Guided Issue emitted.",
        )
        typer.echo(f"Guided Issue written to {orch.run_dir / 'issue_body.md'}")
        return {"status": "GUIDED_ISSUE", "exit_code": 0}

    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=discovery)
    plan = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)

    if not plan.patches and gateway is not None and plan.authorized_spans:
        try:
            plan, _ = synthesize_tier_b_patches(
                repo_root=repo,
                spec=spec,
                plan=plan,
                residual_sites=matched_sites,
                gateway=gateway,
                rejected_dir=orch.run_dir / "rejected_patches",
            )
        except LLMBudgetExhausted as exc:
            typer.echo(f"Tier-B budget exhausted: {exc}", err=True)

    if not plan.patches:
        orch.abort_fail_closed("No patches produced (deterministic or Tier-B)")
        typer.echo(f"Aborted (no patches). Run artifacts: {orch.run_dir}")
        return {"status": "ABORTED", "exit_code": 1}

    if bump_deps:
        plan = update_dependency_manifests(repo_root=repo, spec=spec, plan=plan)

    orch.write_artifact("plan.json", plan.model_dump(mode="json"))
    orch.transition(
        PipelineState.PATCH_PLAN_BUILT,
        reason="tier_a_plan_ready",
        metadata={"files": [p.file for p in plan.patches]},
    )

    with worktree_session(repo, spec) as (wt, base_sha, branch):
        apply_patch_plan(wt, plan)
        commit_patch_plan(wt, plan)
        diff_text = worktree_diff(wt, base_sha)
        orch.transition(PipelineState.PATCH_APPLIED, reason="applied_in_worktree")

        changed_py = [p.file for p in plan.patches if p.file.endswith((".py", ".pyi"))]
        idem = compute_idempotency_key(
            repo_sha=base_sha, spec=spec, config={"dry_run": gh_client is None}
        )
        detected_ver = (
            (
                decision.matched_sdk.resolved_version
                or decision.matched_sdk.declared_spec
                or "unknown"
            )
            if decision.matched_sdk
            else "unknown"
        )

        if not full_verify:
            ruff_res = check_ruff(repo.resolve(), wt, changed_py)
            legacy_res = make_result(
                "legacy_symbols",
                legacy_symbol_findings(wt, spec.deterministic_codemod_rule, changed_py),
            )
            orch.transition(
                PipelineState.VERIFY_L1,
                reason="l1_ruff_and_legacy_checked",
                metadata={"ruff_ok": ruff_res.ok, "legacy_ok": legacy_res.ok},
            )
            if not (ruff_res.ok and legacy_res.ok):
                orch.abort_fail_closed(
                    "L1 static check failed",
                    details=f"ruff: {ruff_res.summary}\nlegacy: {legacy_res.summary}",
                )
                return {"status": "ABORTED", "exit_code": 1}

            eval_hook = eval_hook_for(spec, repo_root=repo, gateway=gateway)
            is_draft = eval_hook.status == "UNVERIFIED"
            draft_note = " Draft PR only: behaviour is unverified." if is_draft else ""
            pr_md = render_pr_body(
                spec=spec,
                plan=plan,
                run_id=orch.run_id,
                idem_key=idem,
                detected_version=detected_ver,
                is_draft=is_draft,
                eval_status=eval_hook.status,
                l1_ruff_status="✅ 0",
                l1_types_status="⚪ skipped (pass --full-verify for dual-venv pyright + L2 + L3)",
                l1_legacy_status="✅ 0",
            )
            orch.write_artifact("diff.patch", diff_text)
            orch.write_artifact("pr_body.md", pr_md)
            orch.emit_report(
                status="DRY_RUN_L1_VERIFIED",
                summary=f"Branch {branch} patched & L1 checked locally ({len(plan.patches)} files)."
                + draft_note,
            )
            typer.echo(f"Dry-run complete ({orch.run_id}): artifacts at {orch.run_dir}")
            if draft_note:
                typer.echo(draft_note.strip())
            return {"status": "DRY_RUN_L1_VERIFIED", "exit_code": 0}

        # Full L1 -> L2 -> L3 verification path
        _mig = MigrationResult(base_repo=repo.resolve(), patched_repo=wt, spec=spec, plan=plan)
        try:
            envs = prepare_environments(_mig.base_repo, orch.run_dir, spec)
        except EnvPrepError as exc:
            orch.abort_fail_closed("Environment prep failed", details=str(exc))
            return {"status": "ABORTED", "exit_code": 1}

        l1_res = run_l1(
            _mig.base_repo,
            wt,
            [p.file for p in plan.patches],
            spec.deterministic_codemod_rule,
            envs.base_python,
            envs.target_python,
        )
        orch.transition(
            PipelineState.VERIFY_L1,
            reason="full_l1_complete",
            metadata={"ok": l1_res.ok},
        )
        repair_attempts = 0
        while not l1_res.ok and gateway is not None and repair_attempts < 3:
            repair_attempts += 1
            orch.transition(
                PipelineState.REPAIR_LOOP,
                reason=f"l1_repair_attempt_{repair_attempts}",
            )
            try:
                repaired_plan, _ = synthesize_tier_b_patches(
                    repo_root=wt,
                    spec=spec,
                    plan=plan,
                    residual_sites=matched_sites,
                    gateway=gateway,
                    failure_feedback=l1_res.failures()[:3000],
                    rejected_dir=orch.run_dir / "rejected_patches",
                )
            except LLMBudgetExhausted:
                break
            if len(repaired_plan.patches) <= len(plan.patches):
                orch.abort_fail_closed("L1 repair produced no applicable edit")
                return {"status": "ABORTED", "exit_code": 1}
            new_only = repaired_plan.model_copy(
                update={"patches": repaired_plan.patches[len(plan.patches) :]}
            )
            if apply_patch_plan(wt, new_only):
                commit_patch_plan(wt, new_only)
                plan = repaired_plan
                diff_text = worktree_diff(wt, base_sha)
                orch.transition(PipelineState.PATCH_APPLIED, reason="repair_applied")
                l1_res = run_l1(
                    _mig.base_repo,
                    wt,
                    [p.file for p in plan.patches],
                    spec.deterministic_codemod_rule,
                    envs.base_python,
                    envs.target_python,
                )
                orch.transition(
                    PipelineState.VERIFY_L1,
                    reason="full_l1_complete",
                    metadata={"ok": l1_res.ok},
                )

        orch.write_artifact("l1_result.json", l1_res.model_dump(mode="json"))
        if not l1_res.ok:
            orch.abort_fail_closed("L1 static check failed", details=l1_res.failures())
            if leftovers := leftover_checks(spec, wt, plan=plan):
                orch.transition(PipelineState.GUIDED_ISSUE, reason="l1_failed_with_old_usage_left")
                issue_md = render_guided_issue_body(
                    spec=spec,
                    reason="L1 static check failed and old usage is left outside the plan",
                    decided_by="l1_static",
                    call_sites=matched_sites,
                    coupled_surfaces=spec.blast_radius_hints.coupled_surfaces,
                    idem_key=idem,
                    scaffold=build_migration_scaffold(spec),
                    evidence_signals=[f"{c.call_id}: {c.detail}" for c in leftovers],
                )
                orch.write_artifact("issue_body.md", issue_md)
                typer.echo(f"L1 failed; Guided Issue written to {orch.run_dir / 'issue_body.md'}")
            return {"status": "ABORTED", "exit_code": 1}

        orch.transition(PipelineState.VERIFY_L2, reason="running_l2_sandbox")
        l2_res = run_l2(_mig.base_repo, wt, envs, spec, plan, orch.run_dir)
        while (
            l2_res.status not in ("L2_PASS", "STALE_MOCK_RESOLVED", "BASE_BROKEN")
            and gateway is not None
            and repair_attempts < 3
        ):
            repair_attempts += 1
            orch.transition(
                PipelineState.REPAIR_LOOP,
                reason=f"l2_repair_attempt_{repair_attempts}",
            )
            try:
                repaired_plan, _ = synthesize_tier_b_patches(
                    repo_root=wt,
                    spec=spec,
                    plan=plan,
                    residual_sites=matched_sites,
                    gateway=gateway,
                    failure_feedback=f"L2 {l2_res.status}: {l2_res.patched_tests.summary}"[:3000],
                    rejected_dir=orch.run_dir / "rejected_patches",
                )
            except LLMBudgetExhausted:
                break
            if len(repaired_plan.patches) <= len(plan.patches):
                orch.abort_fail_closed("L2 repair produced no applicable edit")
                return {"status": "ABORTED", "exit_code": 1}
            new_only = repaired_plan.model_copy(
                update={"patches": repaired_plan.patches[len(plan.patches) :]}
            )
            if apply_patch_plan(wt, new_only):
                commit_patch_plan(wt, new_only)
                plan = repaired_plan
                diff_text = worktree_diff(wt, base_sha)
                orch.transition(PipelineState.PATCH_APPLIED, reason="repair_applied")
                l1_recheck = run_l1(
                    _mig.base_repo,
                    wt,
                    [p.file for p in plan.patches],
                    spec.deterministic_codemod_rule,
                    envs.base_python,
                    envs.target_python,
                )
                orch.transition(
                    PipelineState.VERIFY_L1,
                    reason="post_repair_l1",
                    metadata={"ok": l1_recheck.ok},
                )
                if not l1_recheck.ok:
                    orch.abort_fail_closed("L1 static check failed after L2 LLM repair")
                    return {"status": "ABORTED", "exit_code": 1}
                orch.transition(PipelineState.VERIFY_L2, reason="running_l2_sandbox")
                l2_res = run_l2(_mig.base_repo, wt, envs, spec, plan, orch.run_dir)

        orch.write_artifact("l2_result.json", l2_res.model_dump(mode="json"))
        if l2_res.status not in ("L2_PASS", "STALE_MOCK_RESOLVED", "BASE_BROKEN"):
            orch.abort_fail_closed(f"L2 verification failed ({l2_res.status})")
            return {"status": "ABORTED", "exit_code": 1}
        if l2_res.status == "STALE_MOCK_RESOLVED":
            try:
                plan = apply_test_repair(repo, wt, plan, l2_res.repair_patches)
            except GitDeliveryError as exc:
                orch.abort_fail_closed("L2 test repair could not be applied", details=str(exc))
                return {"status": "ABORTED", "exit_code": 1}
            repaired_files = sorted({r.file for r in l2_res.repair_patches})
            repair_ruff = check_ruff(_mig.base_repo, wt, repaired_files)
            repair_legacy = make_result(
                "legacy_symbols",
                legacy_symbol_findings(wt, spec.deterministic_codemod_rule, repaired_files),
            )
            if not (repair_ruff.ok and repair_legacy.ok):
                orch.abort_fail_closed(
                    "L1 static check failed after L2 test repair",
                    details=f"ruff: {repair_ruff.summary}\nlegacy: {repair_legacy.summary}",
                )
                return {"status": "ABORTED", "exit_code": 1}
            diff_text = worktree_diff(wt, base_sha)

        orch.transition(PipelineState.VERIFY_L3, reason="running_l3_contract")
        recorded, recorder_warnings = collect_recorded_requests(wt, orch.run_dir)
        for warning in recorder_warnings:
            typer.echo(f"WARNING: {warning}", err=True)
        sb_venv = orch.run_dir / "target-sandbox-venv"
        live_runner = build_live_sandbox_runner(
            stripe_test_key=stripe_test_key,
            openai_dry_run_key=openai_dry_run_key,
            target_venv=sb_venv if sb_venv.is_dir() else envs.target_python.parent.parent,
        )
        l3_res = run_l3(
            spec=spec,
            plan=plan,
            patched_repo=wt,
            target_python=envs.target_python,
            recorded_requests=recorded,
            sandbox_live_runner=live_runner,
        )
        while not l3_res.ok and gateway is not None and repair_attempts < 3:
            repair_attempts += 1
            orch.transition(
                PipelineState.REPAIR_LOOP,
                reason=f"l3_repair_attempt_{repair_attempts}",
            )
            l3_feedback = "; ".join(
                f"{c.method}({c.call_id}): {c.detail}" for c in l3_res.checks if not c.ok
            )
            try:
                repaired_plan, _ = synthesize_tier_b_patches(
                    repo_root=wt,
                    spec=spec,
                    plan=plan,
                    residual_sites=matched_sites,
                    gateway=gateway,
                    failure_feedback=l3_feedback[:3000],
                    rejected_dir=orch.run_dir / "rejected_patches",
                )
            except LLMBudgetExhausted:
                break
            if len(repaired_plan.patches) <= len(plan.patches):
                break
            new_only = repaired_plan.model_copy(
                update={"patches": repaired_plan.patches[len(plan.patches) :]}
            )
            if apply_patch_plan(wt, new_only):
                commit_patch_plan(wt, new_only)
                plan = repaired_plan
                diff_text = worktree_diff(wt, base_sha)
                orch.transition(PipelineState.PATCH_APPLIED, reason="repair_applied")
                l1_re = run_l1(
                    _mig.base_repo,
                    wt,
                    [p.file for p in plan.patches],
                    spec.deterministic_codemod_rule,
                    envs.base_python,
                    envs.target_python,
                )
                orch.transition(
                    PipelineState.VERIFY_L1,
                    reason="post_l3_repair_l1",
                    metadata={"ok": l1_re.ok},
                )
                if not l1_re.ok:
                    orch.abort_fail_closed("L1 static check failed after L3 repair")
                    return {"status": "ABORTED", "exit_code": 1}
                orch.transition(PipelineState.VERIFY_L2, reason="post_l3_repair_l2")
                orch.transition(PipelineState.VERIFY_L3, reason="running_l3_contract")
                l3_res = run_l3(
                    spec=spec,
                    plan=plan,
                    patched_repo=wt,
                    target_python=envs.target_python,
                    recorded_requests=recorded,
                    sandbox_live_runner=live_runner,
                )

        orch.write_artifact("plan.json", plan.model_dump(mode="json"))

        if recorder_warnings:
            l3_res = l3_res.model_copy(
                update={"warnings": [*l3_res.warnings, *recorder_warnings]}
            )
        if bump_deps:
            deps_ok, dep_errors = verify_dependency_manifests(
                patched_repo=wt,
                spec=spec,
                target_sdk_resolved=envs.target_sdk_resolved,
            )
            if not deps_ok:
                from patchwright.verify.l3.common import make_check

                l3_res = l3_res.model_copy(
                    update={
                        "checks": [
                            *l3_res.checks,
                            *[make_check(f"deps:{i}", msg) for i, msg in enumerate(dep_errors)],
                        ]
                    }
                )
        orch.write_artifact("l3_result.json", l3_res.model_dump(mode="json"))
        report = build_verification_report(
            base_sdk_resolved=envs.base_sdk_resolved,
            target_sdk_resolved=envs.target_sdk_resolved,
            l1_ruff=l1_res.ruff,
            l1_types=l1_res.types,
            l2=l2_res,
            l3=l3_res,
            nondeterminism_eval=eval_hook_for(spec, repo_root=repo, gateway=gateway),
        )
        orch.write_artifact("verification_report.json", report.model_dump(mode="json"))

        if report.verdict == "FAIL_CLOSED":
            orch.transition(PipelineState.GUIDED_ISSUE, reason="l3_downgraded_to_guided_issue")
            issue_md = render_guided_issue_body(
                spec=spec,
                reason="; ".join(report.verdict_reasons) or "L3 contract verification failed",
                decided_by="l3_contract",
                call_sites=matched_sites,
                coupled_surfaces=spec.blast_radius_hints.coupled_surfaces,
                idem_key=idem,
                scaffold=build_migration_scaffold(spec),
                evidence_signals=[
                    f"[{c.method}] {c.call_id}: {c.detail}"
                    for c in report.l3_checks
                    if not c.ok
                ],
            )
            orch.write_artifact("issue_body.md", issue_md)
            if gh_client is not None:
                _deliver_issue_safely(
                    orch=orch,
                    gh_client=gh_client,
                    spec=spec,
                    issue_md=issue_md,
                    idem=idem,
                )
            orch.emit_report(
                status="GUIDED_ISSUE_DOWNGRADE",
                summary=f"L3 blocked Auto-PR for {spec.spec_id}; Guided Issue written.",
            )
            typer.echo(
                f"L3 blocked Auto-PR; Guided Issue written to {orch.run_dir / 'issue_body.md'}"
            )
            return {"status": "GUIDED_ISSUE", "exit_code": 0}

        is_draft = report.verdict == "PASS_DRAFT_ONLY"
        orch.transition(
            PipelineState.PR_DRAFT_OPENED if is_draft else PipelineState.PR_OPENED,
            reason=f"verdict={report.verdict}",
        )
        pr_md = render_pr_body(
            spec=spec,
            plan=plan,
            run_id=orch.run_id,
            idem_key=idem,
            detected_version=envs.base_sdk_resolved or detected_ver,
            is_draft=is_draft,
            l1_ruff_status="✅ 0" if l1_res.ruff.ok else f"❌ {l1_res.ruff.new_errors}",
            l1_types_status="✅ 0" if l1_res.types.ok else f"❌ {l1_res.types.new_errors}",
            l1_legacy_status="✅ 0" if l1_res.legacy_symbols.ok else "❌ legacy",
            l2_status=f"✅ {l2_res.status}" if l2_res.ok else f"⚠️ {l2_res.status}",
            l3_status=f"✅ {len(l3_res.checks)}/{len(l3_res.checks)} checks",
            eval_status=report.nondeterminism_eval.status,
        )
        orch.write_artifact("diff.patch", diff_text)
        orch.write_artifact("pr_body.md", pr_md)
        if gh_client is not None:
            pr_title = f"Patchwright: migrate {spec.spec_id}" + (" [DRAFT]" if is_draft else "")
            try:
                delivery = gh_client.deliver_pr(
                    repo_root=repo,
                    branch=branch,
                    base_branch=target_base_branch,
                    spec_id=spec.spec_id,
                    title=pr_title,
                    body=pr_md,
                    idem_key=idem,
                    draft=is_draft,
                )
                orch.write_artifact("delivery.json", delivery.model_dump(mode="json"))
                typer.echo(
                    f"GitHub PR {delivery.action} (#{delivery.number}): {delivery.url}"
                )
            except GitDeliveryError as exc:
                orch.write_artifact(
                    "delivery.json",
                    {"kind": "pr", "action": "failed", "branch": branch, "error": str(exc)},
                )
                typer.secho(
                    f"GitHub delivery failed (local branch `{branch}` & pr_body.md preserved): {exc}",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
        orch.emit_report(
            status=report.verdict,
            summary=f"Branch {branch} verified ({report.verdict}); dry-run artifacts ready.",
        )
        typer.echo(f"Full dry-run verified ({report.verdict}): artifacts at {orch.run_dir}")
        return {"status": report.verdict, "exit_code": 0}


def apply_test_repair(
    repo: Path, worktree: Path, plan: PatchPlan, repairs: list[FilePatch]
) -> PatchPlan:
    """Apply and commit the test repair that made L2 green. Returns the plan with the repair.

    The engine's own patch of a repaired file gets a new diff, because L3 finds calls with it.
    """
    repair = plan.model_copy(update={"patches": repairs})
    if not apply_patch_plan(worktree, repair):
        raise GitDeliveryError("L2 reported a repair, but gave no patch for it")
    commit_patch_plan(worktree, repair)
    repaired_files = {r.file for r in repairs}
    patches = list(plan.patches)
    replaced_test_mock_files: set[str] = set()
    for i, patch in enumerate(patches):
        if patch.file in repaired_files:
            text = (worktree / patch.file).read_bytes().decode("utf-8")
            new_diff = make_test_patch(repo, patch.file, text).hunks
            patches[i] = patch.model_copy(update={"hunks": new_diff})
            if patch.role == PatchRole.TEST_MOCK:
                replaced_test_mock_files.add(patch.file)
    extra_repairs = [r for r in repairs if r.file not in replaced_test_mock_files]
    return plan.model_copy(update={"patches": [*patches, *extra_repairs]})


def _create_github_client(repo: Path, repo_slug: str | None) -> GitHubDeliveryClient:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise GitDeliveryError(
            "GITHUB_TOKEN is required for live delivery (pass --dry-run to render locally)."
        )
    slug = repo_slug or parse_github_repo_slug(repo)
    if not slug:
        raise GitDeliveryError(
            "Could not infer owner/repo from git origin; pass --repo-slug or set GITHUB_REPOSITORY."
        )
    return GitHubDeliveryClient(token=token, repo_slug=slug)


def _deliver_issue_safely(
    *,
    orch: RunOrchestrator,
    gh_client: GitHubDeliveryClient,
    spec: ChangeSpec,
    issue_md: str,
    idem: str,
) -> None:
    try:
        delivery = gh_client.deliver_guided_issue(
            spec_id=spec.spec_id,
            title=f"Patchwright: manual migration required ({spec.spec_id})",
            body=issue_md,
            idem_key=idem,
        )
        orch.write_artifact("delivery.json", delivery.model_dump(mode="json"))
        typer.echo(
            f"GitHub Guided Issue {delivery.action} (#{delivery.number}): {delivery.url}"
        )
    except GitDeliveryError as exc:
        orch.write_artifact(
            "delivery.json",
            {"kind": "guided_issue", "action": "failed", "spec_id": spec.spec_id, "error": str(exc)},
        )
        typer.secho(f"GitHub issue delivery failed: {exc}", fg=typer.colors.YELLOW, err=True)


def _optional_llm_gateway(run_dir: Path) -> LLMGateway | None:
    cfg = LLMConfig.from_env_and_toml()
    if not cfg.model:
        return None
    return LLMGateway(cfg, audit_log_path=run_dir / "llm_calls.jsonl")


def eval_hook_for(
    spec: ChangeSpec,
    *,
    repo_root: Path | None = None,
    gateway: LLMGateway | None = None,
) -> EvalHookResult:
    """Execute `.patchwright/evals.yaml` when present, or return UNVERIFIED/NOT_APPLICABLE."""
    if not spec.nondeterministic_behavior:
        return EvalHookResult(status="NOT_APPLICABLE")
    if repo_root is not None:
        return run_eval_hook(repo_root=repo_root, spec=spec, gateway=gateway)
    return EvalHookResult(
        status="UNVERIFIED",
        notes="Behaviour can change at runtime; no evals runner has verified it.",
    )


def collect_recorded_requests(patched_repo: Path, run_dir: Path) -> tuple[list[dict], list[str]]:
    """Record the HTTP the patched repo's tests send, in the L2 target sandbox venv.

    Returns (requests, warnings). Any recorder failure is a warning. Requests seen before a crash
    are still returned, because a bad one must block. A healthy run without tests or without
    traffic is not a warning.
    """
    venv = run_dir / "target-sandbox-venv"
    if not venv.is_dir():
        return [], [f"HTTP recorder skipped: target sandbox venv not found at {venv}"]
    try:
        return run_recorded_http_in_sandbox(patched_repo, venv, run_dir), []
    except RecorderError as exc:
        return exc.requests, [f"HTTP recorder did not run properly, so it covers no call: {exc}"]
    except Exception as exc:  # noqa: BLE001 - any recorder failure becomes a warning, never a pass
        return [], [f"HTTP recorder failed, so no recorded-traffic evidence was used: {exc}"]


@app.command()
def scan(
    repo: Annotated[
        Path, typer.Option("--repo", help="Path to target git repository.")
    ] = Path("."),
    registry: Annotated[str, typer.Option("--registry")] = "registry/index.json",
    specs: Annotated[str, typer.Option("--specs")] = "",
    strict: Annotated[
        bool, typer.Option("--strict", help="Require signed ChangeSpec bundles.")
    ] = False,
    public_key: Annotated[
        Path | None, typer.Option("--public-key", help="Optional Ed25519 PEM public key.")
    ] = None,
) -> None:
    """Run registry verification, version/API-pin scoping, and AST call-site discovery."""
    try:
        spec_ids = [s.strip() for s in specs.split(",") if s.strip()] or None
        pub_bytes = public_key.read_bytes() if public_key else None
        loaded_specs = load_specs_from_registry(
            registry, spec_ids=spec_ids, public_key_pem=pub_bytes, strict=strict
        )
        snapshot = build_repo_snapshot(repo)
    except PatchwrightError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=exc.exit_code) from exc

    typer.echo(
        f"Repo SHA: {snapshot.repo_sha[:12]} | SDKs: {len(snapshot.sdks)} | Pins: {len(snapshot.api_pins)}"
    )
    active_specs = []
    for spec in loaded_specs:
        decision = evaluate_applicability(snapshot, spec)
        typer.echo(f"  [{decision.status.value}] {spec.spec_id}: {decision.reason}")
        if decision.status != ApplicabilityStatus.SKIP_NOT_APPLICABLE:
            active_specs.append(spec)

    if active_specs:
        discovery = PythonAdapter().discover(repo, active_specs)
        typer.echo(f"Call sites discovered: {len(discovery.call_sites)}")
        for site in discovery.call_sites:
            typer.echo(
                f"  - {site.span.file}:{site.span.start_line} {site.symbol_path} "
                f"(conf={site.confidence:.2f}, rules={','.join(site.rule_ids)})"
            )


@app.command()
def apply(
    spec: Annotated[str, typer.Option("--spec", help="Target ChangeSpec ID.")],
    repo: Annotated[
        Path, typer.Option("--repo", help="Path to target git repository.")
    ] = Path("."),
    registry: Annotated[str, typer.Option("--registry")] = "registry/index.json",
    runs_dir: Annotated[Path, typer.Option("--runs-dir")] = Path("runs"),
) -> None:
    """Synthesize and apply deterministic Tier-A patches in an isolated git worktree."""
    try:
        loaded = load_specs_from_registry(registry, spec_ids=[spec])
        target_spec = loaded[0]
        discovery = PythonAdapter().discover(repo, [target_spec])
        plan = build_tier_a_patch_plan(repo_root=repo, spec=target_spec, discovery=discovery)
        plan = apply_proactive_test_sync(repo_root=repo, spec=target_spec, plan=plan)
        if not plan.patches:
            typer.echo(f"No deterministic Tier-A patches needed for {spec}.")
            return
        orch = RunOrchestrator(runs_root=runs_dir)
        with worktree_session(repo, target_spec) as (wt, base_sha, branch):
            modified = apply_patch_plan(wt, plan)
            shas = commit_patch_plan(wt, plan)
            diff_text = worktree_diff(wt, base_sha)
            orch.write_artifact("diff.patch", diff_text)
            typer.echo(
                f"Applied {len(modified)} file(s) on {branch} ({len(shas)} commit(s)); diff saved to {orch.run_dir / 'diff.patch'}"
            )
    except PatchwrightError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=exc.exit_code) from exc


@app.command()
def verify(
    run_id: Annotated[str, typer.Option("--run", help="Run ID to verify locally.")],
    runs_dir: Annotated[
        Path, typer.Option("--runs-dir", help="Root runs directory containing run_id.")
    ] = Path("runs"),
    repo: Annotated[
        Path | None, typer.Option("--repo", help="Optional override path to target git repository.")
    ] = None,
    stripe_test_key: Annotated[
        str,
        typer.Option(
            "--stripe-test-key",
            help="Opt-in Stripe test-mode key (sk_test_...) for isolated live L3 probe.",
        ),
    ] = "",
    openai_dry_run: Annotated[
        bool,
        typer.Option(
            "--openai-dry-run",
            help="Opt-in 1-token OpenAI live L3 probe using OPENAI_DRY_RUN_KEY.",
        ),
    ] = False,
) -> None:
    """Re-run L1/L2/L3 verification deterministically against saved run artifacts."""
    run_dir = runs_dir / run_id
    if not run_dir.is_dir():
        typer.secho(f"Run directory not found: {run_dir}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    openai_dry_key = os.environ.get("OPENAI_DRY_RUN_KEY", "").strip() if openai_dry_run else ""
    if stripe_test_key:
        from patchwright.verify.l3 import validate_stripe_test_key

        try:
            validate_stripe_test_key(stripe_test_key)
        except ValueError as exc:
            typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
    if openai_dry_run and not openai_dry_key:
        typer.secho(
            "Error: --openai-dry-run requires OPENAI_DRY_RUN_KEY in environment.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    summary_file = run_dir / "specs_summary.json"
    if summary_file.is_file():
        summary_rows = json.loads(summary_file.read_text(encoding="utf-8"))
        target_dirs = [Path(row["run_dir"]) for row in summary_rows if Path(row["run_dir"]).is_dir()]
    else:
        target_dirs = [run_dir]

    all_ok = True
    for item_dir in target_dirs:
        spec_file = item_dir / "spec.json"
        plan_file = item_dir / "plan.json"
        meta_file = item_dir / "run_meta.json"
        if not (spec_file.is_file() and plan_file.is_file() and meta_file.is_file()):
            typer.echo(f"Skipping {item_dir.name}: missing spec.json/plan.json/run_meta.json")
            continue
        spec_obj = ChangeSpec.model_validate_json(spec_file.read_text(encoding="utf-8"))
        plan_obj = PatchPlan.model_validate_json(plan_file.read_text(encoding="utf-8"))
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        target_repo = (repo or Path(meta["repo"])).resolve()
        base_sha = str(meta["base_sha"])

        wt_root = target_repo / ".patchwright" / "verify_wt"
        wt_root.mkdir(parents=True, exist_ok=True)
        wt = wt_root / f"{item_dir.name}-{uuid.uuid4().hex[:8]}"
        add_proc = subprocess.run(
            ["git", "-C", str(target_repo), "worktree", "add", "--detach", str(wt), base_sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode != 0:
            typer.secho(
                f"git worktree add failed for {spec_obj.spec_id}: {add_proc.stderr.strip()}",
                fg=typer.colors.RED,
                err=True,
            )
            all_ok = False
            continue
        try:
            apply_patch_plan(wt, plan_obj)
            envs = prepare_environments(target_repo, item_dir, spec_obj)
            l1_res = run_l1(
                target_repo,
                wt,
                [p.file for p in plan_obj.patches],
                spec_obj.deterministic_codemod_rule,
                envs.base_python,
                envs.target_python,
            )
            l2_res = run_l2(target_repo, wt, envs, spec_obj, plan_obj, item_dir) if l1_res.ok else None
            if l2_res is not None and l2_res.status == "STALE_MOCK_RESOLVED":
                repair_sub = plan_obj.model_copy(update={"patches": l2_res.repair_patches})
                apply_patch_plan(wt, repair_sub)
            recorded, rec_warnings = (
                collect_recorded_requests(wt, item_dir) if l2_res is not None else ([], [])
            )
            sb_venv = item_dir / "target-sandbox-venv"
            live_runner = build_live_sandbox_runner(
                stripe_test_key=stripe_test_key or None,
                openai_dry_run_key=openai_dry_key or None,
                target_venv=sb_venv if sb_venv.is_dir() else envs.target_python.parent.parent,
            )
            l3_res = (
                run_l3(
                    spec=spec_obj,
                    plan=plan_obj,
                    patched_repo=wt,
                    target_python=envs.target_python,
                    recorded_requests=recorded,
                    sandbox_live_runner=live_runner,
                )
                if l1_res.ok
                else None
            )
            if l3_res is not None and rec_warnings:
                l3_res = l3_res.model_copy(
                    update={"warnings": [*l3_res.warnings, *rec_warnings]}
                )
            report = build_verification_report(
                base_sdk_resolved=envs.base_sdk_resolved,
                target_sdk_resolved=envs.target_sdk_resolved,
                l1_ruff=l1_res.ruff,
                l1_types=l1_res.types,
                l2=l2_res,
                l3=l3_res,
                nondeterminism_eval=eval_hook_for(spec_obj, repo_root=target_repo),
            )
            (item_dir / "recheck_report.json").write_text(
                json.dumps(report.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8"
            )
            typer.echo(f"[{spec_obj.spec_id}] verdict={report.verdict}")
            if report.verdict == "FAIL_CLOSED":
                all_ok = False
        finally:
            subprocess.run(
                ["git", "-C", str(target_repo), "worktree", "remove", "--force", str(wt)],
                capture_output=True,
                check=False,
            )
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
            subprocess.run(
                ["git", "-C", str(target_repo), "worktree", "prune"],
                capture_output=True,
                check=False,
            )

    if not all_ok:
        raise typer.Exit(code=1)


@registry_app.command("build")
def registry_build(
    rules_dir: Annotated[Path, typer.Option("--rules")] = Path("rules"),
    out_dir: Annotated[Path, typer.Option("--out")] = Path("registry"),
    private_key: Annotated[
        Path | None, typer.Option("--private-key", help="Optional Ed25519 PEM private key.")
    ] = None,
) -> None:
    """Compile ChangeSpec bundles and index.json from OpenAPI diffs and curated rules."""
    try:
        key_bytes = private_key.read_bytes() if private_key else None
        index = build_registry(rules_dir=rules_dir, out_dir=out_dir, private_key_pem=key_bytes)
    except PatchwrightError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    typer.echo(f"Compiled {len(index.entries)} ChangeSpec(s) into {out_dir / 'index.json'}")


@registry_app.command("draft")
def registry_draft(
    spec_id: Annotated[str, typer.Option("--spec-id")],
    vendor: Annotated[str, typer.Option("--vendor")] = "openai",
    title: Annotated[str, typer.Option("--title")] = "TODO: describe breaking API change",
    rules_dir: Annotated[Path, typer.Option("--rules")] = Path("rules"),
) -> None:
    """Draft a rule YAML into rules/_drafts/ for human review."""
    path = draft_rule(spec_id=spec_id, vendor=vendor, title=title, rules_dir=rules_dir)
    typer.echo(f"Wrote draft rule to {path} (move to rules/<vendor>/ after human review)")


@bench_app.command("run")
def bench_run(
    suite: Annotated[
        str, typer.Option("--suite", help="Benchmark suite. Only dev for now.")
    ] = "dev",
    seeds: Annotated[int, typer.Option("--seeds", min=1, help="Runs per case.")] = 1,
    newest_sdks: Annotated[
        bool, typer.Option("--newest-sdks", help="Use the newest SDKs instead of the frozen ones.")
    ] = False,
) -> None:
    """Run the benchmark cases and save the scores. Exit code 1 means an unsafe PR."""
    root = Path(__file__).resolve().parents[2]
    if suite != "dev" or not (root / "evals" / "runner" / "bench.py").is_file():
        typer.echo("Only `--suite dev` works, and only in a checkout of the repository.", err=True)
        raise typer.Exit(code=2)
    sys.path.insert(0, str(root))  # evals/ is not part of the installed package
    from evals.runner.bench import BenchError, run_suite

    try:
        safe = run_suite(root, suite, seeds, newest_sdks)
    except BenchError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    if not safe:
        typer.secho("Unsafe Auto-PR Escape Rate is above 0%.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@bench_app.command("select-local")
def bench_select_local(
    manifest: Annotated[
        Path | None, typer.Option("--manifest", help="Local candidate model manifest.")
    ] = Path("evals/model_manifest.yaml"),
) -> None:
    """Run head-to-head local model selection protocol."""
    typer.echo(f"Local model selection not yet implemented (manifest={manifest}).")
    raise typer.Exit(code=1)
