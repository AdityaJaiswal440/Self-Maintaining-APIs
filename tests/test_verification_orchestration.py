import json
from pathlib import Path

import pytest

from patchwright.schemas.models import ToolResult, ToolStatus
from patchwright.verify import verification_orchestration as orchestration
from patchwright.verify.env_prep import Environments, EnvPrepError
from patchwright.verify.l1_static import L1Result
from tests.verify_fixtures import make_migration

ENVS = Environments(Path("/v/base/python"), Path("/v/target/python"), "0.28.1", "1.50.0")


def l1_result(ok: bool) -> L1Result:
    status = ToolStatus.PASS if ok else ToolStatus.FAIL
    result = ToolResult(tool="t", status=status, ok=ok)
    return L1Result(ruff=result, types=result, legacy_symbols=result)


def stub(monkeypatch: pytest.MonkeyPatch, l1_ok: bool = True) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(orchestration, "prepare_environments", lambda *args: ENVS)
    monkeypatch.setattr(
        orchestration, "run_l1", lambda *args: calls.append(args) or l1_result(l1_ok)
    )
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


def test_l1_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub(monkeypatch, l1_ok=False)
    result = orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "work")
    assert result.status == "L1_FAIL"
    assert result.l1 is not None and not result.l1.ok


def test_environment_failure_skips_l1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub(monkeypatch)

    def fail(*args: object) -> Environments:
        raise EnvPrepError("resolver conflict")

    monkeypatch.setattr(orchestration, "prepare_environments", fail)
    result = orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "work")
    assert (result.status, result.error, result.l1) == ("ENV_FAILED", "resolver conflict", None)
    assert calls == []


@pytest.mark.parametrize("files", [(), ("../outside.py",), ("/etc/passwd",), ("typo.py",)])
def test_rejects_bad_patch_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: tuple[str, ...]
) -> None:
    stub(monkeypatch)
    with pytest.raises(ValueError):
        orchestration.verification_orchestration(make_migration(tmp_path, files), tmp_path / "work")


def test_work_dir_must_be_outside_the_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub(monkeypatch)
    with pytest.raises(ValueError, match="outside"):
        orchestration.verification_orchestration(make_migration(tmp_path), tmp_path / "base" / "w")
