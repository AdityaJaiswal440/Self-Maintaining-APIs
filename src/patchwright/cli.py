"""Typer CLI entrypoint for Patchwright."""

from pathlib import Path
from typing import Annotated

import typer

from patchwright import __version__
from patchwright.delivery import (
    apply_patch_plan,
    commit_patch_plan,
    compute_idempotency_key,
    render_digest_issue_body,
    render_pr_body,
    worktree_diff,
    worktree_session,
)
from patchwright.discovery import PythonAdapter
from patchwright.orchestrator import PatchwrightError, RunOrchestrator, ensure_clean_git_repo
from patchwright.patch import apply_proactive_test_sync, build_tier_a_patch_plan
from patchwright.registry.compiler import build_registry, draft_rule
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import PipelineState, Severity
from patchwright.scoping.evaluator import (
    ApplicabilityStatus,
    build_repo_snapshot,
    evaluate_applicability,
)
from patchwright.verify.l1_static import check_ruff, legacy_symbol_findings, make_result

app = typer.Typer(
    name="patchwright",
    help="Self-maintaining API migrations for Python repositories.",
    no_args_is_help=True,
)
registry_app = typer.Typer(help="Compile, draft, and inspect ChangeSpec registry bundles.")
bench_app = typer.Typer(help="Run offline benchmarks and local-model selection.")

app.add_typer(registry_app, name="registry")
app.add_typer(bench_app, name="bench")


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
) -> None:
    """Execute the Patchwright migration pipeline (Phase 2 deterministic dry-run)."""
    if not dry_run:
        typer.secho(
            "Live GitHub PR delivery arrives in Phase 5; pass --dry-run for local verified artifacts.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    orch = RunOrchestrator(runs_root=runs_dir)
    try:
        head_sha, _branch = ensure_clean_git_repo(repo)
        spec_ids = [s.strip() for s in specs.split(",") if s.strip()] or None
        pub_bytes = public_key.read_bytes() if public_key else None
        loaded_specs = load_specs_from_registry(
            registry, spec_ids=spec_ids, public_key_pem=pub_bytes, strict=strict
        )
    except PatchwrightError as exc:
        orch.abort_fail_closed(str(exc))
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=exc.exit_code) from exc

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

    if include_optional and optional_applicable and not mandatory_specs:
        orch.transition(PipelineState.DIGEST_ISSUE, reason="optional_digest_only")
        idem = compute_idempotency_key(repo_sha=head_sha, spec=optional_applicable[0])
        digest_md = render_digest_issue_body(optional_specs=optional_applicable, idem_key=idem)
        orch.write_artifact("digest_body.md", digest_md)
        orch.emit_report(status="DIGEST_ISSUE", summary="Rendered optional feature digest")
        typer.echo(f"Dry-run digest written to {orch.run_dir / 'digest_body.md'}")
        return

    if not mandatory_specs:
        orch.transition(PipelineState.VERSION_SCOPED, reason="all_specs_outside_range")
        orch.transition(PipelineState.SKIPPED_NOT_APPLICABLE, reason="no_applicable_specs")
        orch.emit_report(status="SKIPPED_NOT_APPLICABLE", summary="No applicable specs")
        typer.echo(f"Skipped (no applicable specs). Run artifacts: {orch.run_dir}")
        return

    orch.transition(PipelineState.VERSION_SCOPED, reason="applicable_specs_found")
    adapter = PythonAdapter()
    spec, decision = mandatory_specs[0]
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
        return

    orch.transition(PipelineState.BLAST_RADIUS_EVALUATED, reason="tier_a_eligible_check")
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=discovery)
    plan = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)

    if not plan.patches:
        orch.abort_fail_closed("No deterministic patches produced (Tier-B / Blast Router in Phase 3-4)")
        typer.echo(f"Aborted (no deterministic patches). Run artifacts: {orch.run_dir}")
        raise typer.Exit(code=1)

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
            raise typer.Exit(code=1)

        idem = compute_idempotency_key(
            repo_sha=base_sha, spec=spec, config={"dry_run": True}
        )
        detected_ver = (
            (decision.matched_sdk.resolved_version or decision.matched_sdk.declared_spec or "unknown")
            if decision.matched_sdk
            else "unknown"
        )
        pr_md = render_pr_body(
            spec=spec,
            plan=plan,
            run_id=orch.run_id,
            idem_key=idem,
            detected_version=detected_ver,
            l1_ruff_status="✅ 0",
            l1_types_status="⚪ skipped (run full verify in Phase 3)",
            l1_legacy_status="✅ 0",
        )
        orch.write_artifact("diff.patch", diff_text)
        orch.write_artifact("pr_body.md", pr_md)
        orch.emit_report(
            status="DRY_RUN_L1_VERIFIED",
            summary=f"Branch {branch} patched & L1 checked locally ({len(plan.patches)} files).",
        )
        typer.echo(f"Dry-run complete ({orch.run_id}): artifacts at {orch.run_dir}")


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
) -> None:
    """Re-run L1/L2/L3 verification for an existing run artifact."""
    typer.echo(f"Patchwright verify not yet implemented (run_id={run_id}).")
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
        str, typer.Option("--suite", help="Benchmark suite: dev | holdout | all.")
    ] = "dev",
    seeds: Annotated[int, typer.Option("--seeds", help="Seeds per case.")] = 3,
) -> None:
    """Run offline benchmark cases and record metrics to eval_ledger.sqlite."""
    typer.echo(f"Benchmark run not yet implemented (suite={suite}, seeds={seeds}).")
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
