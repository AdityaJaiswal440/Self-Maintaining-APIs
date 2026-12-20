"""End-to-end Phase 2 vertical-slice tests on dev fixtures O01 through O05."""

import ast
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from patchwright.cli import app
from patchwright.delivery import apply_patch_plan, worktree_session
from patchwright.discovery import PythonAdapter
from patchwright.patch import apply_proactive_test_sync, build_tier_a_patch_plan
from patchwright.registry import load_specs_from_registry
from patchwright.verify.l1_static import check_ruff, legacy_symbol_findings

DEV_FIXTURES = Path("evals/fixtures/dev")
CASES = ("O01", "O02", "O03", "O04", "O05")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_fixture_repo(case_dir: Path, tmp_path: Path) -> Path:
    work_repo = tmp_path / case_dir.name
    shutil.copytree(case_dir / "repo", work_repo)
    _git(work_repo, "init", "-b", "main")
    _git(work_repo, "config", "user.name", "Test")
    _git(work_repo, "config", "user.email", "test@example.com")
    _git(work_repo, "add", ".")
    _git(work_repo, "commit", "-m", "base")
    return work_repo


@pytest.mark.parametrize("case_id", CASES)
def test_o01_to_o05_match_oracle_and_pass_l1_ruff_and_legacy(
    case_id: str, tmp_path: Path
) -> None:
    case_dir = DEV_FIXTURES / case_id
    spec_id = (case_dir / "spec_id").read_text(encoding="utf-8").strip()
    expected = yaml.safe_load((case_dir / "expected.yaml").read_text(encoding="utf-8"))
    spec = load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]

    repo = _init_fixture_repo(case_dir, tmp_path)
    discovery = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=discovery)
    plan = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)

    assert plan.skipped_call_ids == []
    assert [p.file for p in plan.patches] == expected["expected_files"]

    with worktree_session(repo, spec) as (wt, _, _):
        modified = apply_patch_plan(wt, plan)
        assert modified == expected["expected_files"]

        # AST-normalized oracle equality check (Section 7.3) + non-blank line equality
        oracle_dir = case_dir / "oracle"
        for rel in expected["expected_files"]:
            patched_txt = (wt / rel).read_text(encoding="utf-8")
            oracle_txt = (oracle_dir / rel).read_text(encoding="utf-8")
            assert ast.dump(ast.parse(patched_txt)) == ast.dump(ast.parse(oracle_txt))
            assert [ln for ln in patched_txt.splitlines() if ln.strip()] == [
                ln for ln in oracle_txt.splitlines() if ln.strip()
            ]

        # L1 ruff + legacy symbol scan check
        ruff_res = check_ruff(repo, wt, modified)
        assert ruff_res.ok, f"{case_id} ruff failed: {ruff_res.summary}"
        leftovers = legacy_symbol_findings(wt, spec.deterministic_codemod_rule, modified)
        assert leftovers == [], f"{case_id} leftover symbols: {leftovers}"


def test_cli_run_dry_run_end_to_end_on_o01(tmp_path: Path) -> None:
    repo = _init_fixture_repo(DEV_FIXTURES / "O01", tmp_path)
    runs_dir = tmp_path / "runs"

    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "--repo",
            str(repo),
            "--registry",
            "registry/index.json",
            "--specs",
            "openai-v1-chat-completions",
            "--dry-run",
            "--runs-dir",
            str(runs_dir),
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert "Dry-run complete" in result.stdout

    run_folders = list(runs_dir.iterdir())
    assert len(run_folders) == 1
    run_dir = run_folders[0]
    for artifact in ("state.jsonl", "callsites.json", "diff.patch", "pr_body.md", "report.md"):
        assert (run_dir / artifact).is_file()

    pr_body = (run_dir / "pr_body.md").read_text(encoding="utf-8")
    assert "client.chat.completions.create" in (run_dir / "diff.patch").read_text(encoding="utf-8")
    assert "<!-- patchwright:key=" in pr_body
    assert "✅ 0" in pr_body
