"""L2 coordination. Containers are replaced by scripted (exit code, output) pairs.

Only the last tests use real containers, and are skipped without Docker.
"""

import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from patchwright.schemas.models import AuthorizedSpan, MigrationResult, PatchRole, ToolStatus
from patchwright.verify import docker_sandbox, l2
from patchwright.verify.docker_sandbox import Execution, SandboxError, SandboxImage
from patchwright.verify.env_prep import Environments, EnvPrepError, create_sandbox_venv
from tests.test_l3_hardening import OPENAI_V1, edit, load_spec, migrate
from tests.test_stale_mock import ASSERTION_TEST, MOCK_LINE, pytest_output, spec_with
from tests.verify_fixtures import make_migration

PASSED = (0, "3 passed\n")
IMAGE = SandboxImage("sha256:abc", "3.11", "aarch64-unknown-linux-gnu")
ENVS = Environments(
    Path("/v/base/python"),
    Path("/v/target/python"),
    "0.28.1",
    "1.50.0",
    base_requirements=Path("/r/base.txt"),
    target_requirements=Path("/r/target.txt"),
)
STALE = (1, pytest_output(("test_chat.py::test_ask", "test_ask", ["test_chat.py:3: ", MOCK_LINE])))
BROKEN = (
    1,
    pytest_output(
        ("test_chat.py::test_ask", "test_ask", ["test_chat.py:2: ", "chat.py:1: TypeError"])
    ),
)


class FakeSandbox:
    """Returns the scripted outcome for each execution name."""

    def __init__(self, outcomes: dict[str, tuple[int, str] | Exception]) -> None:
        self.outcomes = outcomes
        self.runs: dict[str, tuple[Path, Path, bool]] = {}
        self.with_key: list[str] = []
        self.test_files: dict[str, str] = {}

    def run_tests(
        self,
        name: str,
        image: SandboxImage,
        repo: Path,
        venv: Path,
        log_dir: Path,
        writable: bool,
        extra_env: dict[str, str] | None = None,
    ) -> Execution:
        assert image == IMAGE
        self.runs[name] = (repo, venv, writable)
        if extra_env:
            self.with_key.append(name)
        if (repo / "test_chat.py").is_file():
            self.test_files[name] = (repo / "test_chat.py").read_text()
        outcome = self.outcomes[name]
        if isinstance(outcome, Exception):
            raise outcome
        exit_code, output = outcome
        log_path = log_dir / f"{name}.log"
        log_path.write_text(output)
        return Execution(
            name=name,
            command=["docker"],
            exit_code=exit_code,
            timed_out=exit_code == 124,
            seconds=1.0,
            writable_copy=writable,
            log_path=str(log_path),
        )


@pytest.fixture
def migration(tmp_path: Path) -> MigrationResult:
    result = make_migration(tmp_path)
    (result.patched_repo / "test_chat.py").write_text(ASSERTION_TEST)
    return result.model_copy(update={"spec": spec_with()})


def run(
    migration: MigrationResult,
    monkeypatch: pytest.MonkeyPatch,
    authorized: bool = False,
    **outcomes: tuple[int, str] | Exception,
) -> tuple[l2.L2Result, FakeSandbox]:
    fake = FakeSandbox(outcomes)
    monkeypatch.setattr(docker_sandbox, "find_image", lambda: IMAGE)
    monkeypatch.setattr(docker_sandbox, "run_tests", fake.run_tests)
    monkeypatch.setattr(l2, "create_sandbox_venv", lambda venv_dir, *args: venv_dir)
    plan = migration.plan
    if authorized:
        mock_span = AuthorizedSpan(
            file="test_chat.py",
            start_line=3,
            end_line=5,
            role=PatchRole.TEST_MOCK,
            source_reason="test_mock_assertion",
        )
        plan = plan.model_copy(update={"authorized_spans": [mock_span]})
    run_dir = migration.base_repo.parent / "run"
    run_dir.mkdir(exist_ok=True)
    result = l2.run_l2(
        migration.base_repo, migration.patched_repo, ENVS, migration.spec, plan, run_dir
    )
    return result, fake


def test_each_side_uses_its_own_worktree_and_environment(migration, monkeypatch) -> None:
    result, fake = run(migration, monkeypatch, l2_base=PASSED, l2_patched=PASSED)
    run_dir = migration.base_repo.parent / "run"
    assert fake.runs == {
        "l2_base": (migration.base_repo, run_dir / "base-sandbox-venv", False),
        "l2_patched": (migration.patched_repo, run_dir / "target-sandbox-venv", False),
    }
    assert (result.status, result.ok) == ("L2_PASS", True)
    assert result.stale_mock.classification == "NONE"


def test_sandbox_venvs_are_built_from_the_matching_requirements(monkeypatch, migration) -> None:
    calls = []
    monkeypatch.setattr(l2, "create_sandbox_venv", lambda *args: calls.append(args) or args[0])
    l2.prepare_sandbox_venvs(IMAGE, migration.base_repo, ENVS, migration.spec, Path("/run"))
    assert [(c[0].name, c[1], c[4]) for c in calls] == [
        ("base-sandbox-venv", ENVS.base_requirements, ("openai", "0.28.1")),
        ("target-sandbox-venv", ENVS.target_requirements, ("openai", "1.50.0")),
    ]


def test_broken_base_is_never_a_pass(migration, monkeypatch) -> None:
    result, fake = run(migration, monkeypatch, l2_base=(1, "1 failed"), l2_patched=PASSED)
    assert "l2_patched" in fake.runs
    assert (result.status, result.ok) == ("BASE_BROKEN", False)
    assert result.base_tests.status == ToolStatus.BASE_BROKEN
    assert result.patched_tests.status == ToolStatus.PASS


def test_broken_base_does_not_blame_the_migration(migration, monkeypatch) -> None:
    result, _ = run(migration, monkeypatch, l2_base=(1, "1 failed"), l2_patched=STALE)
    assert result.status == "BASE_BROKEN"
    assert result.patched_tests.new_errors == 0
    assert result.stale_mock.classification == "NONE"


@pytest.mark.parametrize(
    ("outcome", "text"), [((5, ""), "no tests"), ((124, ""), "Timed out")], ids=["none", "timeout"]
)
def test_base_without_tests_or_timed_out_is_broken(migration, monkeypatch, outcome, text) -> None:
    result, _ = run(migration, monkeypatch, l2_base=outcome, l2_patched=PASSED)
    assert result.base_tests.status == ToolStatus.BASE_BROKEN
    assert text in result.base_tests.summary


def test_patched_timeout_is_distinct_from_failure(migration, monkeypatch) -> None:
    result, _ = run(migration, monkeypatch, l2_base=PASSED, l2_patched=(124, ""))
    assert result.patched_tests.status == ToolStatus.TIMEOUT
    assert result.status == "CODE_BROKEN"


def test_application_failure(migration, monkeypatch) -> None:
    result, _ = run(migration, monkeypatch, l2_base=PASSED, l2_patched=BROKEN)
    assert (result.status, result.patched_tests.status) == ("AMBIGUOUS", ToolStatus.FAIL)
    (migration.patched_repo / "test_chat.py").write_text("def test_ask():\n    ask()\n")
    result, _ = run(migration, monkeypatch, l2_base=PASSED, l2_patched=BROKEN)
    assert (result.status, result.patched_tests.new_errors) == ("CODE_BROKEN", 1)


def test_docker_error_keeps_earlier_results(migration, monkeypatch) -> None:
    result, _ = run(migration, monkeypatch, l2_base=PASSED, l2_patched=SandboxError("daemon gone"))
    assert (result.status, result.error) == ("L2_ERROR", "daemon gone")
    assert result.base_tests.ok
    assert result.patched_tests.status == ToolStatus.SKIPPED


def test_nothing_runs_if_the_sandbox_cannot_be_prepared(migration, monkeypatch) -> None:
    def fail(*args: object) -> None:
        raise EnvPrepError("no Linux wheel")

    fake = FakeSandbox({})
    monkeypatch.setattr(docker_sandbox, "find_image", lambda: IMAGE)
    monkeypatch.setattr(docker_sandbox, "run_tests", fake.run_tests)
    monkeypatch.setattr(l2, "create_sandbox_venv", fail)
    run_dir = migration.base_repo.parent / "run"
    result = l2.run_l2(
        migration.base_repo,
        migration.patched_repo,
        ENVS,
        migration.spec,
        migration.plan,
        run_dir,
    )
    assert (result.status, result.error, fake.runs) == ("L2_ERROR", "no Linux wheel", {})


def test_unauthorized_stale_mock_is_not_repaired(migration, monkeypatch) -> None:
    result, fake = run(migration, monkeypatch, l2_base=PASSED, l2_patched=STALE)
    assert (result.status, result.ok) == ("STALE_MOCK", False)
    assert "l2_patched_rerun" not in fake.runs
    assert (result.repair_rerun, result.repair_patches) == (None, [])


def test_authorized_repair_is_rerun_once_and_keeps_the_evidence(migration, monkeypatch) -> None:
    result, fake = run(
        migration, monkeypatch, True, l2_base=PASSED, l2_patched=STALE, l2_patched_rerun=PASSED
    )
    assert (result.status, result.ok) == ("STALE_MOCK_RESOLVED", True)
    assert "model=" in fake.test_files["l2_patched_rerun"]
    assert (migration.patched_repo / "test_chat.py").read_text() == ASSERTION_TEST
    assert result.repair_patches[0].file == "test_chat.py"
    assert result.patched_tests.status == ToolStatus.FAIL
    assert result.stale_mock.classification == "STALE_MOCK"
    log_dir = migration.base_repo.parent / "run/l2"
    assert (log_dir / "l2_patched.log").read_text() == STALE[1]
    assert (log_dir / "l2_patched_rerun.log").read_text() == PASSED[1]
    saved = json.loads((log_dir / "l2_result.json").read_text())
    assert saved == result.model_dump(mode="json")
    stale = json.loads((log_dir / "stale_mock.json").read_text())
    assert stale["classification"] == "STALE_MOCK"
    assert not fake.runs["l2_patched_rerun"][0].exists()  # the temporary copy is gone


def test_repair_that_stays_red_is_not_resolved(migration, monkeypatch) -> None:
    result, fake = run(
        migration, monkeypatch, True, l2_base=PASSED, l2_patched=STALE, l2_patched_rerun=STALE
    )
    assert (result.status, result.ok) == ("STALE_MOCK", False)
    assert len(fake.runs) == 3


def test_tests_that_write_to_the_repo_use_a_copy_on_both_sides(migration, monkeypatch) -> None:
    read_only = (1, "OSError: [Errno 30] Read-only file system: 'x.db'\n")
    result, fake = run(
        migration, monkeypatch, l2_base=read_only, l2_base_writable=PASSED, l2_patched=PASSED
    )
    assert result.status == "L2_PASS"
    assert fake.runs["l2_patched"][2] is True
    assert any("disposable copy" in warning for warning in result.warnings)
    assert (migration.base_repo.parent / "run/l2/l2_base.log").read_text() == read_only[1]


NO_KEY = (
    2,
    "E   openai.OpenAIError: Missing credentials. Please set the `OPENAI_API_KEY` or "
    + "`OPENAI_ADMIN_KEY` environment variable.\n",
)


def test_patched_tests_that_need_a_key_are_rerun_once_with_a_dummy_key(
    migration, monkeypatch
) -> None:
    result, fake = run(
        migration, monkeypatch, l2_base=PASSED, l2_patched=NO_KEY, l2_patched_dummy_key=PASSED
    )
    assert result.status == "L2_PASS"
    assert fake.with_key == ["l2_patched_dummy_key"]
    assert any("dummy key" in warning for warning in result.warnings)


def test_patched_tests_that_fail_with_the_dummy_key_too_are_blocked(migration, monkeypatch) -> None:
    (migration.patched_repo / "test_chat.py").write_text("def test_ask():\n    ask()\n")
    result, fake = run(
        migration, monkeypatch, l2_base=PASSED, l2_patched=NO_KEY, l2_patched_dummy_key=BROKEN
    )
    assert (result.status, len(fake.runs)) == ("CODE_BROKEN", 3)


def test_repaired_mocks_are_rerun_with_the_dummy_key_too(migration, monkeypatch) -> None:
    outcomes = {"l2_patched": NO_KEY, "l2_patched_dummy_key": STALE, "l2_patched_rerun": PASSED}
    result, fake = run(migration, monkeypatch, True, l2_base=PASSED, **outcomes)
    assert result.status == "STALE_MOCK_RESOLVED"
    assert fake.with_key == ["l2_patched_dummy_key", "l2_patched_rerun"]


@pytest.mark.parametrize(
    ("base", "patched"),
    [((1, "1 failed"), NO_KEY), (PASSED, BROKEN), (PASSED, PASSED)],
    ids=["broken base", "other failure", "no failure"],
)
def test_dummy_key_is_not_used_without_need(migration, monkeypatch, base, patched) -> None:
    _, fake = run(migration, monkeypatch, l2_base=base, l2_patched=patched)
    assert list(fake.runs) == ["l2_base", "l2_patched"]


# ---------- real containers ----------
CHAT = """import os

import openai

openai.api_key = os.getenv("OPENAI_API_KEY")


def build_messages(question):
    return [{"role": "user", "content": question.strip()}]


def ask(question):
    response = openai.ChatCompletion.create(model="gpt-4o", messages=build_messages(question))
    return response["choices"][0]["message"]["content"]
"""
TESTS = """import os

import pytest

from chat import ask, build_messages


def test_messages():
    assert build_messages(" hi ") == [{"role": "user", "content": "hi"}]
"""
LIVE_TEST = """

@pytest.mark.skipif(not os.getenv("OPENAI_API_KEY"), reason="needs a real key")
def test_live():
    assert ask("Say hi")
"""


@pytest.fixture(scope="module")
def sandbox_venvs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    try:
        image = docker_sandbox.find_image()
    except (SandboxError, OSError) as exc:
        pytest.skip(f"Docker or the patchwright-sandbox:1 image is not available: {exc}")
    root = tmp_path_factory.mktemp("l2-venvs")
    venvs = {}
    for version in ("0.28.1", "1.55.3", "3.76.1"):
        requirements = root / f"{version}.txt"
        requirements.write_text(f"openai=={version}\npytest==8.3.5\n")
        venvs[version] = create_sandbox_venv(
            root / version, requirements, image.python_version, image.uv_platform,
            ("openai", version), Path(sys.executable), root, root / "install.log",
        )  # fmt: skip
    return venvs


def run_in_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    venvs: dict[str, Path],
    tests: str,
    *edits: tuple[str, str],
    version: str = "3.76.1",
) -> l2.L2Result:
    """The real L2 on a small repo that the real engine migrated. The client is made at import."""
    base, patched, run_dir = tmp_path / "base", tmp_path / "patched", tmp_path / "run"
    base.mkdir()
    run_dir.mkdir()
    (base / "chat.py").write_text(CHAT)
    (base / "test_chat.py").write_text(tests)
    shutil.copytree(base, patched)
    spec = load_spec(OPENAI_V1)
    plan = migrate(patched, spec)
    for before, after in edits:
        edit(patched, "chat.py", before, after)
    monkeypatch.setattr(l2, "create_sandbox_venv", lambda *args: venvs[args[4][1]])
    envs = replace(ENVS, target_sdk_resolved=version)
    return l2.run_l2(base, patched, envs, spec, plan, run_dir)


@pytest.mark.parametrize("version", ["1.55.3", "3.76.1"])
def test_repo_with_a_live_test_is_compared_in_docker(
    tmp_path, monkeypatch, sandbox_venvs, version
) -> None:
    result = run_in_docker(tmp_path, monkeypatch, sandbox_venvs, TESTS + LIVE_TEST, version=version)
    assert result.status == "L2_PASS", result
    # The live test is skipped on both sides, so the same tests are compared.
    assert "1 passed, 1 skipped" in result.base_tests.summary
    assert "1 passed, 1 skipped" in result.patched_tests.summary


def test_broken_patch_in_a_repo_with_a_live_test_is_blocked_in_docker(
    tmp_path, monkeypatch, sandbox_venvs
) -> None:
    broken = ("question.strip()", "question")
    result = run_in_docker(tmp_path, monkeypatch, sandbox_venvs, TESTS + LIVE_TEST, broken)
    assert result.status == "CODE_BROKEN", result
    assert "test_messages" in result.patched_tests.summary


def test_repo_that_needs_the_dummy_key_passes_in_docker(
    tmp_path, monkeypatch, sandbox_venvs
) -> None:
    result = run_in_docker(tmp_path, monkeypatch, sandbox_venvs, TESTS)
    assert result.status == "L2_PASS", result
    assert any("dummy key" in warning for warning in result.warnings)
