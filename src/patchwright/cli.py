"""Typer CLI entrypoint for Patchwright."""

from pathlib import Path
from typing import Annotated

import typer

from patchwright import __version__
from patchwright.orchestrator import PatchwrightError
from patchwright.registry.compiler import build_registry, draft_rule
from patchwright.registry.loader import load_specs_from_registry
from patchwright.scoping.evaluator import build_repo_snapshot, evaluate_applicability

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
) -> None:
    """Execute the full end-to-end Patchwright migration pipeline."""
    typer.echo(
        f"Patchwright run not yet implemented (repo={repo}, registry={registry}, dry_run={dry_run})."
    )
    raise typer.Exit(code=1)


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
    """Run registry verification and dependency/API-pin scoping (discovery in Phase 2)."""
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

    typer.echo(f"Repo SHA: {snapshot.repo_sha[:12]} | SDKs: {len(snapshot.sdks)} | Pins: {len(snapshot.api_pins)}")
    for spec in loaded_specs:
        decision = evaluate_applicability(snapshot, spec)
        typer.echo(f"  [{decision.status.value}] {spec.spec_id}: {decision.reason}")


@app.command()
def apply(
    spec: Annotated[str, typer.Option("--spec", help="Target ChangeSpec ID.")],
    repo: Annotated[
        Path, typer.Option("--repo", help="Path to target git repository.")
    ] = Path("."),
) -> None:
    """Synthesize and apply patches in an isolated git worktree."""
    typer.echo(f"Patchwright apply not yet implemented (repo={repo}, spec={spec}).")
    raise typer.Exit(code=1)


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
