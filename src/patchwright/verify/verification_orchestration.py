"""Coordinates verification of one migration. Only L1 exists today; L2 and L3 slot in after it."""

import hashlib
from pathlib import Path
from typing import Literal

from pydantic import Field

from patchwright.schemas.models import MigrationResult, Strict
from patchwright.verify.l1 import L1Result, run_l1
from patchwright.verify.utils import EnvPrepError, prepare_environments

DEFAULT_WORK_DIR = Path.home() / ".cache" / "patchwright"


class VerificationResult(Strict):
    """L1-only result. `L1_PASS` is not permission to open a PR (that needs L2 and L3)."""

    spec_id: str
    status: Literal["L1_PASS", "L1_FAIL", "ENV_FAILED"]
    changed_files: list[str]
    base_sdk_resolved: str | None = None
    target_sdk_resolved: str | None = None
    l1: L1Result | None = None
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
    run_dir: str


def get_changed_files(migration: MigrationResult) -> list[str]:
    files = sorted({patch.file for patch in migration.plan.patches})
    if not files:
        raise ValueError("The patch plan changes no files, so there is nothing to verify")
    for file in files:
        if Path(file).is_absolute() or ".." in Path(file).parts or file.startswith("-"):
            raise ValueError(f"Patch paths must be relative to the repo root: {file}")
        if not any((r / file).is_file() for r in (migration.base_repo, migration.patched_repo)):
            raise ValueError(f"The patch plan names a file that does not exist: {file}")
    return files


def check_inputs(
    migration: MigrationResult, base_repo: Path, patched_repo: Path, work_dir: Path
) -> None:
    if not base_repo.is_dir() or not patched_repo.is_dir() or base_repo == patched_repo:
        raise ValueError("base_repo and patched_repo must be two different existing directories")
    if work_dir.is_relative_to(base_repo) or work_dir.is_relative_to(patched_repo):
        raise ValueError("work_dir must be outside the customer's source directories")
    if migration.plan.spec_id != migration.spec.spec_id:
        raise ValueError("The patch plan and the ChangeSpec are for different spec_ids")


def make_run_dir(work_dir: Path, patched_repo: Path, spec_id: str) -> Path:
    """One predictable directory per (patched worktree, spec)."""
    key = hashlib.sha256(f"{patched_repo}\n{spec_id}".encode()).hexdigest()[:12]
    run_dir = work_dir / "verify" / key
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def verification_orchestration(
    migration: MigrationResult, work_dir: Path | None = None
) -> VerificationResult:
    """Prepare base-venv and target-venv, run L1 and return a structured result."""
    base_repo, patched_repo = migration.base_repo.resolve(), migration.patched_repo.resolve()
    work_dir = (work_dir or DEFAULT_WORK_DIR).resolve()
    spec = migration.spec

    check_inputs(migration, base_repo, patched_repo, work_dir)
    changed_files = get_changed_files(migration)
    run_dir = make_run_dir(work_dir, patched_repo, spec.spec_id)
    common = {"spec_id": spec.spec_id, "changed_files": changed_files, "run_dir": str(run_dir)}

    try:
        envs = prepare_environments(base_repo, run_dir, spec)
    except EnvPrepError as error:
        return VerificationResult(**common, status="ENV_FAILED", error=str(error))

    l1 = run_l1(
        base_repo,
        patched_repo,
        changed_files,
        spec.deterministic_codemod_rule,
        envs.base_python,
        envs.target_python,
    )

    return VerificationResult(
        **common,
        status="L1_PASS" if l1.ok else "L1_FAIL",
        l1=l1,
        base_sdk_resolved=envs.base_sdk_resolved,
        target_sdk_resolved=envs.target_sdk_resolved,
        warnings=envs.warnings,
    )
