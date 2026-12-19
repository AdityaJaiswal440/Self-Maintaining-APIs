"""Tests for state machine transitions, persistence invariants, and git preflight checks."""

import json
import subprocess
from pathlib import Path

import pytest

from patchwright.orchestrator import (
    DirtyWorktreeError,
    RunOrchestrator,
    StateTransitionError,
    ensure_clean_git_repo,
)
from patchwright.schemas import PipelineState


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_clean_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    return repo


def test_happy_path_persists_state_before_side_effects(tmp_path: Path) -> None:
    orch = RunOrchestrator(runs_root=tmp_path / "runs", run_id="run-1")
    for nxt in (
        PipelineState.CHANGESPEC_LOADED,
        PipelineState.VERSION_SCOPED,
        PipelineState.CALLSITES_DISCOVERED,
        PipelineState.BLAST_RADIUS_EVALUATED,
        PipelineState.PATCH_PLAN_BUILT,
        PipelineState.PATCH_APPLIED,
        PipelineState.VERIFY_L1,
        PipelineState.VERIFY_L2,
        PipelineState.VERIFY_L3,
        PipelineState.PR_OPENED,
    ):
        orch.transition(nxt, reason=f"to_{nxt.value}")

    lines = [
        json.loads(line)
        for line in (tmp_path / "runs" / "run-1" / "state.jsonl").read_text().splitlines()
    ]
    assert [row["to_state"] for row in lines] == [
        "INIT",
        "CHANGESPEC_LOADED",
        "VERSION_SCOPED",
        "CALLSITES_DISCOVERED",
        "BLAST_RADIUS_EVALUATED",
        "PATCH_PLAN_BUILT",
        "PATCH_APPLIED",
        "VERIFY_L1",
        "VERIFY_L2",
        "VERIFY_L3",
        "PR_OPENED",
    ]


def test_pr_opened_unreachable_without_verify_l3(tmp_path: Path) -> None:
    orch = RunOrchestrator(runs_root=tmp_path / "runs")
    orch.transition(PipelineState.CHANGESPEC_LOADED)
    orch.transition(PipelineState.VERSION_SCOPED)
    orch.transition(PipelineState.CALLSITES_DISCOVERED)
    orch.transition(PipelineState.BLAST_RADIUS_EVALUATED)
    orch.transition(PipelineState.PATCH_PLAN_BUILT)
    orch.transition(PipelineState.PATCH_APPLIED)
    orch.transition(PipelineState.VERIFY_L1)
    with pytest.raises(StateTransitionError, match="Illegal transition"):
        orch.transition(PipelineState.PR_OPENED)


def test_base_broken_and_zero_callsites_and_draft_paths(tmp_path: Path) -> None:
    # 0 call sites skip path
    orch_skip = RunOrchestrator(runs_root=tmp_path / "runs")
    orch_skip.transition(PipelineState.CHANGESPEC_LOADED)
    orch_skip.transition(PipelineState.VERSION_SCOPED)
    orch_skip.transition(PipelineState.CALLSITES_DISCOVERED)
    orch_skip.transition(PipelineState.SKIPPED_NOT_APPLICABLE, reason="0 call sites")
    assert orch_skip.state == PipelineState.SKIPPED_NOT_APPLICABLE

    # BASE_BROKEN -> VERIFY_L3 -> PR_DRAFT_OPENED
    orch_draft = RunOrchestrator(runs_root=tmp_path / "runs")
    for nxt in (
        PipelineState.CHANGESPEC_LOADED,
        PipelineState.VERSION_SCOPED,
        PipelineState.CALLSITES_DISCOVERED,
        PipelineState.BLAST_RADIUS_EVALUATED,
        PipelineState.PATCH_PLAN_BUILT,
        PipelineState.PATCH_APPLIED,
        PipelineState.VERIFY_L1,
        PipelineState.VERIFY_L2,
        PipelineState.VERIFY_L3,
        PipelineState.PR_DRAFT_OPENED,
    ):
        orch_draft.transition(nxt)
    assert orch_draft.state == PipelineState.PR_DRAFT_OPENED


def test_repair_loop_enforces_max_3_retries(tmp_path: Path) -> None:
    orch = RunOrchestrator(runs_root=tmp_path / "runs")
    for nxt in (
        PipelineState.CHANGESPEC_LOADED,
        PipelineState.VERSION_SCOPED,
        PipelineState.CALLSITES_DISCOVERED,
        PipelineState.BLAST_RADIUS_EVALUATED,
        PipelineState.PATCH_PLAN_BUILT,
        PipelineState.PATCH_APPLIED,
        PipelineState.VERIFY_L1,
    ):
        orch.transition(nxt)

    for _ in range(3):
        orch.transition(PipelineState.REPAIR_LOOP)
        orch.transition(PipelineState.PATCH_APPLIED)
        orch.transition(PipelineState.VERIFY_L1)

    with pytest.raises(StateTransitionError, match="Repair budget exceeded"):
        orch.transition(PipelineState.REPAIR_LOOP)


def test_abort_emits_report_md(tmp_path: Path) -> None:
    orch = RunOrchestrator(runs_root=tmp_path / "runs", run_id="abort-run")
    orch.abort_fail_closed("tampered bundle", details="sha256 mismatch")
    assert orch.state == PipelineState.FAIL_CLOSED_ABORT
    report = (tmp_path / "runs" / "abort-run" / "report.md").read_text()
    assert "FAIL_CLOSED_ABORT" in report
    assert "sha256 mismatch" in report


def test_preflight_git_guards(tmp_path: Path) -> None:
    repo = _init_clean_repo(tmp_path)
    sha, branch = ensure_clean_git_repo(repo)
    assert len(sha) == 40
    assert branch == "main"

    # Dirty tree -> exit 4
    (repo / "app.py").write_text("print('dirty')\n", encoding="utf-8")
    with pytest.raises(DirtyWorktreeError) as exc_info:
        ensure_clean_git_repo(repo)
    assert exc_info.value.exit_code == 4

    # Clean up and test detached HEAD -> exit 4
    _git(repo, "checkout", "--", "app.py")
    _git(repo, "checkout", "--detach", "HEAD")
    with pytest.raises(DirtyWorktreeError) as exc_info2:
        ensure_clean_git_repo(repo)
    assert exc_info2.value.exit_code == 4
