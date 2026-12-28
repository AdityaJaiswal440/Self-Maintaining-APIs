"""L2 runtime verification (ARCHITECTURE.md 6.5): base tests, patched tests, stale-mock diagnosis.

A green L2 is not permission to open a PR; L3 must still cover every patched call site.
"""

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from patchwright.schemas.models import (
    ChangeSpec,
    FilePatch,
    PatchPlan,
    StaleMockDiagnosis,
    Strict,
    ToolResult,
    ToolStatus,
)
from patchwright.verify import docker_sandbox, stale_mock
from patchwright.verify.docker_sandbox import Execution, SandboxError, SandboxImage
from patchwright.verify.env_prep import Environments, EnvPrepError, create_sandbox_venv

NO_TESTS_EXIT_CODE = 5
# Signs that the tests need to write into the repo, including the messages SQLite gives.
READ_ONLY_ERRORS = (
    "Read-only file system",
    "attempt to write a readonly database",
    "unable to open database file",
)
# What the OpenAI SDK says when a client is created without a key.
MISSING_KEY_ERROR = re.compile(r"OPENAI_API_KEY\b.* environment variable")
# Enough to create a client, but not to send a request: older SDK versions accept an empty key,
# newer ones the admin key. OPENAI_API_KEY stays empty so that tests which skip themselves
# without a key are still skipped.
DUMMY_KEY = {"OPENAI_API_KEY": "", "OPENAI_ADMIN_KEY": "sk-dummy"}

SKIPPED = ToolResult(tool="pytest", status=ToolStatus.SKIPPED, ok=False, summary="Not run")


L2Status = Literal[
    "L2_PASS",
    "STALE_MOCK_RESOLVED",
    "STALE_MOCK",  # diagnosed, but not repaired to green
    "CODE_BROKEN",
    "AMBIGUOUS",
    "BASE_BROKEN",  # no behavioural signal: L3 must cover every patched call site
    "L2_ERROR",  # the tests could not be run safely
]


class L2Result(Strict):
    """Everything L2 learned. `status` follows the outcomes of the VERIFY_L2 state."""

    status: L2Status
    base_tests: ToolResult = SKIPPED
    patched_tests: ToolResult = SKIPPED
    stale_mock: StaleMockDiagnosis = StaleMockDiagnosis(
        classification="NONE", explanation="Not diagnosed"
    )
    repair_patches: list[FilePatch] = Field(default_factory=list)  # not applied by L2; `run` does
    repair_rerun: ToolResult | None = None
    executions: list[Execution] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("L2_PASS", "STALE_MOCK_RESOLVED")


class L2Run:
    """Collects results step by step, so an error half way keeps what was already learned."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self.executions: list[Execution] = []
        self.warnings: list[str] = []
        self.extra_env: dict[str, str] = {}
        self.results: dict[str, Any] = {}  # L2Result fields known so far

    def execute(
        self, name: str, image: SandboxImage, repo: Path, venv: Path, writable: bool
    ) -> tuple[Execution, str]:
        execution = docker_sandbox.run_tests(
            name, image, repo, venv, self.log_dir, writable, extra_env=self.extra_env
        )
        self.executions.append(execution)
        return execution, docker_sandbox.read_output(Path(execution.log_path))

    def finish(self, status: L2Status, error: str | None = None) -> L2Result:
        result = L2Result(
            status=status,
            executions=self.executions,
            warnings=self.warnings,
            error=error,
            **self.results,
        )
        write_json(self.log_dir / "stale_mock.json", result.stale_mock)
        write_json(self.log_dir / "l2_result.json", result)
        return result


def write_json(path: Path, model: Strict) -> None:
    text = json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True)
    path.write_text(text + "\n", encoding="utf-8")


def describe(execution: Execution, output: str) -> str:
    if execution.timed_out:
        return f"Timed out after {docker_sandbox.TEST_TIMEOUT_SECONDS} s"
    if execution.exit_code == NO_TESTS_EXIT_CODE:
        return "pytest collected no tests"
    return f"pytest exited {execution.exit_code}\n{output[-1500:]}".strip()


def make_base_result(execution: Execution, output: str) -> ToolResult:
    """Anything but a green base suite gives no baseline to compare against."""
    passed = execution.exit_code == 0
    return ToolResult(
        tool="pytest",
        status=ToolStatus.PASS if passed else ToolStatus.BASE_BROKEN,
        ok=passed,
        summary=describe(execution, output),
        log_path=execution.log_path,
    )


def make_patched_result(execution: Execution, output: str, base_ok: bool) -> ToolResult:
    """Failures count as new only if the base suite passed. `-x` stops at the first failure."""
    passed = execution.exit_code == 0
    status = ToolStatus.TIMEOUT if execution.timed_out else ToolStatus.FAIL
    new_errors = max(1, len(stale_mock.parse_failures(output))) if base_ok and not passed else 0
    return ToolResult(
        tool="pytest",
        status=ToolStatus.PASS if passed else status,
        ok=passed,
        new_errors=new_errors,
        summary=describe(execution, output),
        log_path=execution.log_path,
    )


def prepare_sandbox_venvs(
    image: SandboxImage, base_repo: Path, envs: Environments, spec: ChangeSpec, run_dir: Path
) -> tuple[Path, Path]:
    """Build both Linux environments before any container starts (the last networked step)."""
    sides = (
        ("base", envs.base_requirements, envs.base_sdk_resolved),
        ("target", envs.target_requirements, envs.target_sdk_resolved),
    )
    base_venv, target_venv = (
        create_sandbox_venv(
            run_dir / f"{name}-sandbox-venv",
            requirements,
            image.python_version,
            image.uv_platform,
            (spec.sdk_package, version),
            envs.base_python,
            base_repo,
            run_dir / "install.log",
        )
        for name, requirements, version in sides
    )
    return base_venv, target_venv


def run_base_tests(
    run: L2Run, image: SandboxImage, repo: Path, venv: Path
) -> tuple[Execution, str]:
    """Run the base tests, retrying on a disposable copy if they need to write into the repo."""
    execution, output = run.execute("l2_base", image, repo, venv, writable=False)
    if execution.exit_code != 0 and any(message in output for message in READ_ONLY_ERRORS):
        run.warnings.append("Tests write into the repo, so they ran on a disposable copy")
        return run.execute("l2_base_writable", image, repo, venv, writable=True)
    return execution, output


def run_patched_tests(
    run: L2Run, image: SandboxImage, repo: Path, venv: Path, writable: bool, base_ok: bool
) -> tuple[Execution, str]:
    """Run the patched tests, retrying once with a dummy key if the new client needs a key."""
    execution, output = run.execute("l2_patched", image, repo, venv, writable)
    if base_ok and execution.exit_code != 0 and MISSING_KEY_ERROR.search(output):
        run.warnings.append("The patched code needs OPENAI_API_KEY, so it ran with a dummy key")
        run.extra_env = DUMMY_KEY  # also for the rerun with repaired mocks
        return run.execute("l2_patched_dummy_key", image, repo, venv, writable)
    return execution, output


def diagnose_patched(
    patched_repo: Path, base: ToolResult, patched: ToolResult, output: str, spec: ChangeSpec
) -> StaleMockDiagnosis:
    if patched.ok:
        return StaleMockDiagnosis(classification="NONE", explanation="Patched tests passed")
    if not base.ok:
        text = "Base tests are broken, so patched failures cannot be attributed to the migration"
        return StaleMockDiagnosis(classification="NONE", explanation=text)
    if patched.status == ToolStatus.TIMEOUT:
        return StaleMockDiagnosis(classification="CODE_BROKEN", explanation=patched.summary)
    return stale_mock.diagnose(patched_repo, output, spec)


def rerun_with_repair(
    run: L2Run,
    image: SandboxImage,
    patched_repo: Path,
    venv: Path,
    rewrites: dict[str, str],
    writable: bool,
) -> bool:
    """Try the repaired tests once on a temporary copy. The worktree itself is not edited."""
    run.results["repair_patches"] = [
        stale_mock.make_test_patch(patched_repo, file, text) for file, text in rewrites.items()
    ]
    with tempfile.TemporaryDirectory(dir=run.log_dir.parent) as folder:
        copy = Path(folder).resolve() / "repo"
        shutil.copytree(patched_repo, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        for file, text in rewrites.items():
            # Writing through a symlink would change a file outside the copy.
            if not (copy / file).resolve().is_relative_to(copy):
                raise SandboxError(f"Refusing to repair a symlinked test file: {file}")
            (copy / file).write_bytes(text.encode())
        execution, output = run.execute("l2_patched_rerun", image, copy, venv, writable)
    rerun = make_patched_result(execution, output, base_ok=True)
    run.results["repair_rerun"] = rerun
    return rerun.ok


def run_l2(
    base_repo: Path,
    patched_repo: Path,
    envs: Environments,
    spec: ChangeSpec,
    plan: PatchPlan,
    run_dir: Path,
) -> L2Result:
    """Run both test suites in isolated containers and explain any new failure."""
    log_dir = run_dir / "l2"
    shutil.rmtree(log_dir, ignore_errors=True)  # the same run_dir is reused between runs
    log_dir.mkdir(parents=True)
    run = L2Run(log_dir)
    try:
        image = docker_sandbox.find_image()
        if not (envs.base_python.parents[1] / "lib" / f"python{image.python_version}").is_dir():
            run.warnings.append(f"Tests ran on Python {image.python_version}, unlike L1")
        base_venv, target_venv = prepare_sandbox_venvs(image, base_repo, envs, spec, run_dir)

        execution, output = run_base_tests(run, image, base_repo, base_venv)
        base = run.results["base_tests"] = make_base_result(execution, output)

        writable = execution.writable_copy  # both sides must run under the same conditions
        execution, output = run_patched_tests(
            run, image, patched_repo, target_venv, writable, base.ok
        )
        patched = make_patched_result(execution, output, base.ok)
        run.results["patched_tests"] = patched

        diagnosis = diagnose_patched(patched_repo, base, patched, output, spec)
        run.results["stale_mock"] = diagnosis
        if not base.ok:
            return run.finish("BASE_BROKEN")
        if patched.ok:
            return run.finish("L2_PASS")
        rewrites = stale_mock.authorized_rewrites(patched_repo, diagnosis, spec, plan)
        if rewrites and rerun_with_repair(
            run, image, patched_repo, target_venv, rewrites, writable
        ):
            return run.finish("STALE_MOCK_RESOLVED")
        return run.finish(
            "AMBIGUOUS" if diagnosis.classification == "NONE" else diagnosis.classification
        )
    except (EnvPrepError, SandboxError) as error:
        return run.finish("L2_ERROR", error=str(error))
