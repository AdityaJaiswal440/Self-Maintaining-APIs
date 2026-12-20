import json
from pathlib import Path

import pytest

from patchwright.schemas.models import MigrationResult, PatchPlan, ToolResult, ToolStatus
from patchwright.verify import verification_orchestration as orchestration
from patchwright.verify.env_prep import Environments, EnvPrepError
from patchwright.verify.l1_static import L1Result
from patchwright.verify.l2 import L2Result
from tests.verify_fixtures import make_migration

ENVS = Environments(Path("/v/base/python"), Path("/v/target/python"), "0.28.1", "1.50.0")


def l1_result(ok: bool) -> L1Result:
    status = ToolStatus.PASS if ok else ToolStatus.FAIL
    result = ToolResult(tool="t", status=status, ok=ok)
    return L1Result(ruff=result, types=result, legacy_symbols=result)


L2_RESULT = L2Result(status="L2_PASS")


def fake_l2(*args) -> L2Result:
    log_dir = args[-1] / "l2"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "l2_base.log").write_text("1 passed")
    return L2_RESULT


def stub(monkeypatch: pytest.MonkeyPatch, l1_ok: bool = True) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(orchestration, "prepare_environments", lambda *args: ENVS)
    monkeypatch.setattr(
        orchestration, "run_l1", lambda *args: calls.append(args) or l1_result(l1_ok)
    )
    monkeypatch.setattr(orchestration, "run_l2", fake_l2)
    return calls


def test_passes_worktrees_files_and_interpreters_to_l1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = stub(monkeypatch)
    migration = make_migration(tmp_path, files=("b.py", "a.py", "a.py"))
    artifact_dir = tmp_path / "runs" / "run-1"
    result = orchestration.verification_orchestration(
        migration, tmp_path / "work", artifact_dir=artifact_dir
    )
    base_repo, patched_repo, files, rules, base_python, target_python = calls[0]
    assert (base_repo, patched_repo) == (tmp_path / "base", tmp_path / "patched")
    assert files == ["a.py", "b.py"]
    assert rules == migration.spec.deterministic_codemod_rule
    assert (base_python, target_python) == (ENVS.base_python, ENVS.target_python)
    assert result.status == "L1_PASS"
    assert (result.base_sdk_resolved, result.target_sdk_resolved) == ("0.28.1", "1.50.0")
    mirrored = json.loads((artifact_dir / "l1_verification.json").read_text())
    assert mirrored["status"] == "L1_PASS"
    assert mirrored["l2"]["status"] == "L2_PASS"
    assert (artifact_dir / "l2_base.log").read_text() == "1 passed"


def test_l1_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub(monkeypatch, l1_ok=False)
    result = orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "work")
    assert result.status == "L1_FAIL"
    assert result.l1 is not None and not result.l1.ok


def script_l1_and_l2(monkeypatch: pytest.MonkeyPatch, l1_outcomes: list[bool]) -> list[tuple]:
    """Make successive L1 runs return the given outcomes and record the order of all steps."""
    steps: list[tuple] = []
    stub(monkeypatch)
    outcomes = iter(l1_outcomes)
    monkeypatch.setattr(
        orchestration, "run_l1", lambda *a: steps.append(("l1", *a)) or l1_result(next(outcomes))
    )
    monkeypatch.setattr(orchestration, "run_l2", lambda *a: steps.append(("l2", *a)) or L2_RESULT)
    return steps


def test_l1_failure_without_a_repair_step_stops_before_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = script_l1_and_l2(monkeypatch, [False])
    result = orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "work")
    assert [step[0] for step in steps] == ["l1"]
    assert (result.status, result.l2) == ("L1_FAIL", None)


def test_successful_repair_reruns_l1_then_runs_l2_with_the_repaired_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = script_l1_and_l2(monkeypatch, [False, True])
    migration = make_migration(tmp_path)
    added = migration.plan.patches[0].model_copy(update={"file": "a.py"})
    repaired = migration.plan.model_copy(update={"patches": [*migration.plan.patches, added]})

    def repair(current: MigrationResult, l1: L1Result) -> PatchPlan:
        assert current == migration and not l1.ok
        steps.append(("repair",))
        return repaired

    result = orchestration.verification_orchestration(migration, tmp_path / "work", repair=repair)
    assert [step[0] for step in steps] == ["l1", "repair", "l1", "l2"]
    assert steps[2][3] == ["a.py", "chat.py"]
    assert steps[3][1:] == (
        tmp_path / "base",
        tmp_path / "patched",
        ENVS,
        migration.spec,
        repaired,
        Path(result.run_dir),
    )
    assert (result.status, result.l2, result.error) == ("L1_PASS", L2_RESULT, None)
    assert result.changed_files == ["a.py", "chat.py"]


@pytest.mark.parametrize(
    ("edit_accepted", "l1_runs"), [(True, 4), (False, 1)], ids=["l1-still-fails", "edit-rejected"]
)
def test_failed_repair_stops_after_three_attempts_without_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit_accepted: bool, l1_runs: int
) -> None:
    steps = script_l1_and_l2(monkeypatch, [False] * l1_runs)
    repairs: list[L1Result] = []

    def repair(current: MigrationResult, l1: L1Result) -> PatchPlan | None:
        repairs.append(l1)
        return current.plan if edit_accepted else None

    result = orchestration.verification_orchestration(
        make_migration(tmp_path), tmp_path / "work", repair=repair
    )
    assert len(repairs) == 3
    assert [step[0] for step in steps] == ["l1"] * l1_runs
    assert (result.status, result.l2) == ("L1_FAIL", None)
    assert result.error == "L1 failed after 3 repair attempts; L2 was not run"


def test_environment_failure_skips_l1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub(monkeypatch)

    def fail(*args: object) -> Environments:
        raise EnvPrepError("resolver conflict")

    monkeypatch.setattr(orchestration, "prepare_environments", fail)
    result = orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "work")
    assert (result.status, result.error, result.l1) == ("ENV_FAILED", "resolver conflict", None)
    assert (calls, result.l2) == ([], None)


@pytest.mark.parametrize("files", [(), ("../outside.py",), ("/etc/passwd",), ("typo.py",)])
def test_rejects_bad_patch_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: tuple[str, ...]
) -> None:
    stub(monkeypatch)
    with pytest.raises(ValueError):
        orchestration.verification_orchestration(make_migration(tmp_path, files), tmp_path / "work")


def test_work_dir_must_be_outside_the_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub(monkeypatch)
    with pytest.raises(ValueError, match="outside"):
        orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "base" / "w")
