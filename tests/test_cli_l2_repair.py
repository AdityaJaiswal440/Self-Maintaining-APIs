"""A test repair that L2 proved must be in the pull request, or there is no pull request.

The real CLI, engine and L3 run here. Only environments, L1, L2 and the recorder are replaced.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from patchwright import cli
from patchwright.schemas import FilePatch, StaleMockDiagnosis, ToolResult, ToolStatus
from patchwright.verify.env_prep import Environments
from patchwright.verify.l1_static import L1Result
from patchwright.verify.l2 import L2Result
from patchwright.verify.stale_mock import make_test_patch
from tests.test_l3_hardening import stripe_py  # noqa: F401 - fixture
from tests.test_phase2_e2e_o01_o05 import _git

DEV = Path("evals/fixtures/dev")
SPEC = "stripe-paymentintent-source-rename"
BRANCH = f"self-maintain/stripe/{SPEC}"
# The mock check stands directly below the call that the engine changes.
CLOSE_TEST = """from unittest.mock import patch

import stripe


def test_direct_call():
    with patch("stripe.PaymentIntent.create") as mock_pi:
        stripe.PaymentIntent.create(amount=1, currency="usd", source="tok")
        mock_pi.assert_called_with(amount=1, currency="usd", source="tok")
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    shutil.copytree(DEV / "S12" / "repo", path)
    _git(path, "init", "-b", "main")
    commit(path)
    return path


def commit(repo: Path) -> None:
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")


def repair_mock(worktree: Path) -> list[FilePatch]:
    """The repair L2 proposes: the old parameter in the mock check gets its new name."""
    text = (worktree / "test_payments.py").read_bytes().decode("utf-8")
    assert text.count("source=") == 1  # the engine has already changed the direct call
    return [make_test_patch(worktree, "test_payments.py", text.replace("source=", "payment_method="))]


def run(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    python: Path,
    l2_status: str,
    repairs=lambda worktree: [],
) -> tuple[Result, Path, list[str]]:
    """Run --full-verify. Returns the outcome, the run folder and the test files the recorder saw."""
    ok = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    diagnosis = StaleMockDiagnosis(classification="NONE", explanation="-")
    requirements = repo / "requirements.txt"
    envs = Environments(python, python, "1", "2", [], requirements, requirements)
    recorded = []

    def run_l2(base_repo: Path, worktree: Path, *args: object) -> L2Result:
        return L2Result(
            status=l2_status,
            base_tests=ok,
            patched_tests=ok,
            stale_mock=diagnosis,
            repair_patches=repairs(worktree),
        )

    def recorder(worktree: Path, run_dir: Path) -> tuple[list[dict], list[str]]:
        recorded.append((worktree / "test_payments.py").read_text(encoding="utf-8"))
        return [], []

    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)
    monkeypatch.setattr(cli, "run_l1", lambda *a: L1Result(ruff=ok, types=ok, legacy_symbols=ok))
    monkeypatch.setattr(cli, "run_l2", run_l2)
    monkeypatch.setattr(cli, "collect_recorded_requests", recorder)
    if l2_status == "STALE_MOCK_RESOLVED":
        # Simulate a stale mock that proactive sync could not catch before L2 ran.
        monkeypatch.setattr(cli, "apply_proactive_test_sync", lambda **kw: kw["plan"])
    runs = repo.parent / "runs"
    args = ["run", "--repo", str(repo), "--specs", SPEC, "--dry-run", "--full-verify"]
    outcome = CliRunner().invoke(cli.app, [*args, "--runs-dir", str(runs)])
    (run_dir,) = runs.iterdir()
    return outcome, run_dir, recorded


def after_merge(repo: Path, run_dir: Path) -> str:
    """The test file as the customer gets it: the pull request applied to a fresh copy."""
    copy = repo.parent / "merged"
    subprocess.run(["git", "clone", "-q", str(repo), str(copy)], check=True)
    _git(copy, "apply", str((run_dir / "diff.patch").resolve()))
    return (copy / "test_payments.py").read_text(encoding="utf-8")


def test_the_pull_request_contains_the_repair(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    outcome, run_dir, recorded = run(
        repo, monkeypatch, stripe_py, "STALE_MOCK_RESOLVED", repair_mock
    )
    assert outcome.exit_code == 0, outcome.output
    wanted = (DEV / "S12" / "oracle" / "test_payments.py").read_text(encoding="utf-8")
    assert after_merge(repo, run_dir) == wanted
    assert recorded == [wanted]  # everything after L2 already sees the repaired file
    body = (run_dir / "pr_body.md").read_text(encoding="utf-8")
    assert "| `test_payments.py` | test_mock |" in body
    show = ["git", "-C", str(repo), "show", f"{BRANCH}:test_payments.py"]
    assert subprocess.run(show, check=True, capture_output=True, text=True).stdout == wanted


def test_l3_accepts_a_repair_directly_below_a_change_of_the_engine(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    (repo / "test_payments.py").write_text(CLOSE_TEST, encoding="utf-8")
    commit(repo)
    outcome, run_dir, _ = run(repo, monkeypatch, stripe_py, "STALE_MOCK_RESOLVED", repair_mock)
    assert outcome.exit_code == 0, outcome.output
    report = json.loads((run_dir / "verification_report.json").read_text(encoding="utf-8"))
    assert (report["verdict"], report["verdict_reasons"]) == ("PASS", [])
    assert after_merge(repo, run_dir) == CLOSE_TEST.replace("source=", "payment_method=")


def broken_repair(worktree: Path) -> list[FilePatch]:
    (patch,) = repair_mock(worktree)
    return [patch.model_copy(update={"hunks": [patch.hunks[0].replace("cus_1", "cus_9")]})]


@pytest.mark.parametrize("repairs", [broken_repair, lambda worktree: []], ids=["broken", "missing"])
def test_a_repair_that_cannot_be_applied_gives_no_pull_request(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
    repairs,
) -> None:
    outcome, run_dir, recorded = run(repo, monkeypatch, stripe_py, "STALE_MOCK_RESOLVED", repairs)
    assert outcome.exit_code == 1
    assert isinstance(outcome.exception, SystemExit), outcome.exception  # stopped, not crashed
    assert not (run_dir / "pr_body.md").exists()
    assert not (run_dir / "diff.patch").exists()
    assert recorded == []
    last = json.loads((run_dir / "state.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert last["to_state"] == "FAIL_CLOSED_ABORT"
    assert "repair" in last["reason"]


def test_a_normal_pass_gives_the_same_diff_as_before(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    """The run without L2 shows the diff of the engine alone."""
    alone = repo.parent / "engine_only"
    args = ["run", "--repo", str(repo), "--specs", SPEC, "--dry-run", "--runs-dir", str(alone)]
    assert CliRunner().invoke(cli.app, args).exit_code == 0
    (engine_run,) = alone.iterdir()

    outcome, run_dir, _ = run(repo, monkeypatch, stripe_py, "L2_PASS")
    assert outcome.exit_code == 0, outcome.output
    assert (run_dir / "diff.patch").read_bytes() == (engine_run / "diff.patch").read_bytes()
    assert "test_mock" not in (run_dir / "pr_body.md").read_text(encoding="utf-8")


def test_l2_repair_with_ruff_error_fails_closed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    def bad_repair(worktree: Path) -> list[FilePatch]:
        text = (worktree / "test_payments.py").read_text(encoding="utf-8")
        new = "import unused_module\n" + text.replace("source=", "payment_method=")
        return [make_test_patch(worktree, "test_payments.py", new)]

    outcome, run_dir, recorded = run(
        repo, monkeypatch, stripe_py, "STALE_MOCK_RESOLVED", bad_repair
    )
    assert outcome.exit_code == 1
    assert not (run_dir / "pr_body.md").exists()
    assert recorded == []
    last = json.loads((run_dir / "state.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert last["to_state"] == "FAIL_CLOSED_ABORT"
    assert "L1 static check failed" in last["reason"]


@pytest.mark.parametrize(
    "content",
    [
        CLOSE_TEST.replace("\n", "\r\n"),
        CLOSE_TEST.rstrip("\n"),
    ],
    ids=["crlf", "no-eof-newline"],
)
def test_l2_repair_works_with_crlf_and_no_eof_newline(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
    content: str,
) -> None:
    (repo / "test_payments.py").write_bytes(content.encode("utf-8"))
    commit(repo)
    outcome, run_dir, _ = run(repo, monkeypatch, stripe_py, "STALE_MOCK_RESOLVED", repair_mock)
    assert outcome.exit_code == 0, outcome.output
    report = json.loads((run_dir / "verification_report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "PASS"
    copy = repo.parent / "merged_eol"
    subprocess.run(["git", "clone", "-q", str(repo), str(copy)], check=True)
    _git(copy, "apply", str((run_dir / "diff.patch").resolve()))
    assert (copy / "test_payments.py").read_bytes() == content.replace(
        "source=", "payment_method="
    ).encode("utf-8")
