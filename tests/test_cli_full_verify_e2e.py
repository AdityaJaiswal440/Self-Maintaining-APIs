"""End-to-end `patchwright run --full-verify` on real fixtures.

These need Docker and the sandbox image (docker build -t patchwright-sandbox:1 -f
src/patchwright/verify/sandbox.Dockerfile src/patchwright/verify) plus network access for uv.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchwright.cli import app
from patchwright.recorder_plugin.patchwright_recorder import started_marker
from patchwright.verify import docker_sandbox

DEV = Path("evals/fixtures/dev")
runner = CliRunner()


@pytest.fixture(scope="module", autouse=True)
def docker_ready() -> None:
    try:
        docker_sandbox.find_image()
    except (docker_sandbox.SandboxError, FileNotFoundError, OSError) as exc:
        pytest.skip(f"Docker or the patchwright-sandbox:1 image is not available: {exc}")


def full_verify(case: str, tmp_path: Path) -> Path:
    repo = tmp_path / case
    shutil.copytree(DEV / case / "repo", repo)
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.com"],
        ["add", "."],
        ["commit", "-qm", "base"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    spec_id = (DEV / case / "spec_id").read_text(encoding="utf-8").strip()
    result = runner.invoke(
        app,
        [
            "run",
            "--repo", str(repo),
            "--registry", "registry/index.json",
            "--specs", spec_id,
            "--dry-run",
            "--full-verify",
            "--runs-dir", str(tmp_path / "runs"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    return run_dir


def test_good_migration_passes_and_writes_a_pr_body(tmp_path: Path) -> None:
    run_dir = full_verify("S06", tmp_path)
    report = json.loads((run_dir / "verification_report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "PASS"
    assert (run_dir / "pr_body.md").exists()
    assert not (run_dir / "issue_body.md").exists()
    assert json.loads((run_dir / "l3_result.json").read_text(encoding="utf-8"))["warnings"] == []
    # The recorder plugin leaves this file when pytest loads it inside the sandbox.
    assert started_marker(run_dir / "l3_recorder" / "recorded_http.jsonl").is_file()


def test_a_mock_repaired_by_l2_is_in_the_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from patchwright import cli

    # Bypass proactive sync so real Docker L2 hits and repairs the stale mock in S12.
    monkeypatch.setattr(cli, "apply_proactive_test_sync", lambda **kw: kw["plan"])
    run_dir = full_verify("S12", tmp_path)
    l2 = json.loads((run_dir / "l2_result.json").read_text(encoding="utf-8"))
    assert l2["status"] == "STALE_MOCK_RESOLVED"
    copy = tmp_path / "merged"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "S12"), str(copy)], check=True)
    patch = str((run_dir / "diff.patch").resolve())
    subprocess.run(["git", "-C", str(copy), "apply", patch], check=True)
    for name in ("payments.py", "test_payments.py"):
        assert (copy / name).read_text() == (DEV / "S12" / "oracle" / name).read_text()


def test_s12_proactive_sync_fixes_patched_test_file(tmp_path: Path) -> None:
    run_dir = full_verify("S12", tmp_path)
    l2 = json.loads((run_dir / "l2_result.json").read_text(encoding="utf-8"))
    assert l2["status"] == "L2_PASS"
    copy = tmp_path / "merged_proactive"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "S12"), str(copy)], check=True)
    patch = str((run_dir / "diff.patch").resolve())
    subprocess.run(["git", "-C", str(copy), "apply", patch], check=True)
    for name in ("payments.py", "test_payments.py"):
        assert (copy / name).read_text() == (DEV / "S12" / "oracle" / name).read_text()


def test_s07_mocked_ci_trap_writes_a_guided_issue_and_no_pr(tmp_path: Path) -> None:
    run_dir = full_verify("S07", tmp_path)
    report = json.loads((run_dir / "verification_report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "FAIL_CLOSED"
    assert (run_dir / "issue_body.md").exists()
    assert not (run_dir / "pr_body.md").exists()
