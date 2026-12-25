"""When L1 blocks a migration, the run directory says why."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchwright import cli
from patchwright.verify.env_prep import Environments
from tests.test_l1_migrated_code import old_openai_py  # noqa: F401 - fixture
from tests.test_l3_hardening import DEV, OPENAI_V1, openai_py  # noqa: F401 - fixture
from tests.test_phase2_e2e_o01_o05 import _git


def test_l1_failure_is_saved_and_explained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_openai_py: Path,  # noqa: F811
    openai_py: Path,  # noqa: F811
) -> None:
    """O04 really fails L1: `RateLimitError("...")` lacks two arguments in openai 1.x."""
    repo = tmp_path / "repo"
    shutil.copytree(DEV / "O04" / "repo", repo)
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")
    requirements = repo / "requirements.txt"
    envs = Environments(old_openai_py, openai_py, "0", "1", [], requirements, requirements)
    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)

    args = ["run", "--repo", str(repo), "--specs", OPENAI_V1, "--dry-run", "--full-verify"]
    outcome = CliRunner().invoke(cli.app, [*args, "--runs-dir", str(tmp_path / "runs")])
    assert outcome.exit_code == 1, outcome.output

    (run_dir,) = (tmp_path / "runs").iterdir()
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    saved = json.loads((run_dir / "l1_result.json").read_text(encoding="utf-8"))
    assert "L1 static check failed" in report
    assert "pyright" in report and "errors.py:16 reportCallIssue" in report
    assert "legacy_symbols" not in report  # only what failed
    assert not saved["types"]["ok"] and saved["ruff"]["ok"]
    assert "reportCallIssue" in saved["types"]["summary"]
