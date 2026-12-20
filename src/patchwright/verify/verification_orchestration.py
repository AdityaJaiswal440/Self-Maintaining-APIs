"""Coordinates verification of one migration. Runs L1 and L2; L3 slots in after them."""

import hashlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import Field

from patchwright.schemas.models import MigrationResult, PatchPlan, Strict
from patchwright.verify.env_prep import EnvPrepError, prepare_environments
from patchwright.verify.l1_static import L1Result, run_l1
from patchwright.verify.l2 import L2Result, run_l2

DEFAULT_WORK_DIR = Path.home() / ".cache" / "patchwright"
MAX_REPAIR_ATTEMPTS = 3

# The engine's REPAIR_LOOP step (ARCHITECTURE.md 6.4): edits the patched worktree using the failing
# L1 output and returns the updated plan, or None if the proposed edit was rejected.
RepairStep = Callable[[MigrationResult, L1Result], PatchPlan | None]


class VerificationResult(Strict):
    """`status` covers Phase A and L1; `l2` has its own status. Neither permits a PR without L3."""

    spec_id: str
    status: Literal["L1_PASS", "L1_FAIL", "ENV_FAILED"]
    changed_files: list[str]
    base_sdk_resolved: str | None = None
    target_sdk_resolved: str | None = None
    l1: L1Result | None = None
    l2: L2Result | None = None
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


def _mirror_artifacts(
    *, verify_dir: Path, artifact_dir: Path | None, result: VerificationResult
) -> None:
    """Copy install logs, L2 artifacts and the verdict into runs/<run_id>/ when an orchestrator run dir is given."""
    if artifact_dir is None:
        return
    artifact_dir.mkdir(parents=True, exist_ok=True)
    install_log = verify_dir / "install.log"
    if install_log.is_file():
        shutil.copy2(install_log, artifact_dir / "install.log")
    if result.l2 is not None:
        shutil.copytree(verify_dir / "l2", artifact_dir, dirs_exist_ok=True)
    (artifact_dir / "l1_verification.json").write_text(
        json.dumps(result.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def verification_orchestration(
    migration: MigrationResult,
    work_dir: Path | None = None,
    *,
    artifact_dir: Path | None = None,
    repair: RepairStep | None = None,
) -> VerificationResult:
    """Prepare both venvs, run L1 (repairing it if needed), then L2 only once L1 passes."""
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
        res = VerificationResult(**common, status="ENV_FAILED", error=str(error))
        _mirror_artifacts(verify_dir=run_dir, artifact_dir=artifact_dir, result=res)
        return res

    rules, pythons = spec.deterministic_codemod_rule, (envs.base_python, envs.target_python)
    l1 = run_l1(base_repo, patched_repo, changed_files, rules, *pythons)
    attempts = 0
    while not l1.ok and repair is not None and attempts < MAX_REPAIR_ATTEMPTS:
        attempts += 1
        plan = repair(migration, l1)
        if plan is None:  # a rejected edit still uses up an attempt
            continue
        migration = migration.model_copy(update={"plan": plan})
        changed_files = common["changed_files"] = get_changed_files(migration)
        l1 = run_l1(base_repo, patched_repo, changed_files, rules, *pythons)

    l2 = run_l2(base_repo, patched_repo, envs, spec, migration.plan, run_dir) if l1.ok else None

    res = VerificationResult(
        **common,
        status="L1_PASS" if l1.ok else "L1_FAIL",
        l1=l1,
        l2=l2,
        error=None if l1.ok else f"L1 failed after {attempts} repair attempts; L2 was not run",
        base_sdk_resolved=envs.base_sdk_resolved,
        target_sdk_resolved=envs.target_sdk_resolved,
        warnings=envs.warnings,
    )
    _mirror_artifacts(verify_dir=run_dir, artifact_dir=artifact_dir, result=res)
    return res
