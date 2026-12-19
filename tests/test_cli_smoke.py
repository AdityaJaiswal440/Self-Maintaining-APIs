"""Smoke and CLI integration tests for Patchwright CLI commands."""

import json
from pathlib import Path

from typer.testing import CliRunner

from patchwright import __version__
from patchwright.cli import app
from patchwright.orchestrator import EXIT_REGISTRY_ERROR
from patchwright.registry import build_registry

runner = CliRunner()


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert f"patchwright {__version__}" in result.stdout


def test_subcommands_registered() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("run", "scan", "apply", "verify", "registry", "bench"):
        assert cmd in result.stdout


def test_cli_scan_scoping_and_tamper_exit_code_3(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("openai==0.28.1\n", encoding="utf-8")

    result = runner.invoke(
        app,
        ["scan", "--repo", str(repo), "--registry", "registry/index.json"],
    )
    assert result.exit_code == 0
    assert "[APPLICABLE] openai-v1-chat-completions" in result.stdout
    assert "[SKIP_NOT_APPLICABLE] openai-structured-outputs-feature" in result.stdout

    # Copy rules + build + tamper bundle -> CLI exits with code 3 (FR-01)
    rules_dir = tmp_path / "rules"
    (rules_dir / "openai").mkdir(parents=True)
    (rules_dir / "openai" / "s.yaml").write_text(
        """
spec_id: s-1
schema_version: "1"
vendor: openai
sdk_package: openai
title: Test
severity: optional_feature
affected_sdk_range: "<1.0.0"
target_sdk_range: ">=1.0.0"
""",
        encoding="utf-8",
    )
    reg_dir = tmp_path / "reg"
    build_registry(rules_dir=rules_dir, out_dir=reg_dir)
    bundle = reg_dir / "openai" / "s-1.json"
    bad = json.loads(bundle.read_text(encoding="utf-8"))
    bad["title"] = "Tampered"
    bundle.write_text(json.dumps(bad), encoding="utf-8")

    tamper_res = runner.invoke(
        app,
        ["scan", "--repo", str(repo), "--registry", str(reg_dir / "index.json")],
    )
    assert tamper_res.exit_code == EXIT_REGISTRY_ERROR
