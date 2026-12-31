"""A model swap in a repo with .patchwright/evals.yaml: nobody ran the evals, so there is no PR."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchwright import cli
from patchwright.schemas import StaleMockDiagnosis, ToolResult, ToolStatus
from patchwright.verify.env_prep import Environments
from patchwright.verify.l1_static import L1Result
from patchwright.verify.l2 import L2Result
from tests.test_l3_hardening import openai_py  # noqa: F401 - fixture
from tests.test_phase2_e2e_o01_o05 import _git

RETIRE = "openai-model-retire-gpt-4-0613"
MAX_TOKENS = "openai-max-completion-tokens"
EVALS = {".patchwright/evals.yaml": "- name: a\n  messages: []\n  checks: []\n"}


@pytest.fixture(params=["plain", "full-verify"])
def mode(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> list[str]:
    """The extra CLI options. For --full-verify, only environments, L1, L2 and Docker are replaced."""
    if request.param == "plain":
        return []
    python = request.getfixturevalue("openai_py")
    ok = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    none = StaleMockDiagnosis(classification="NONE", explanation="-")
    l2 = L2Result(status="L2_PASS", base_tests=ok, patched_tests=ok, stale_mock=none)
    envs = Environments(python, python, "1", "2")
    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)
    monkeypatch.setattr(cli, "run_l1", lambda *a: L1Result(ruff=ok, types=ok, legacy_symbols=ok))
    monkeypatch.setattr(cli, "run_l2", lambda *a: l2)
    monkeypatch.setattr(cli, "collect_recorded_requests", lambda *a: ([], []))
    return ["--full-verify"]


def dry_run(
    tmp_path: Path,
    mode: list[str],
    spec_id: str,
    files: dict[str, str],
    model: str = '"gpt-4-0613"',
) -> Path:
    app = (
        "import os\n\nfrom openai import OpenAI\n\nclient = OpenAI()\n\n\ndef ask(q):\n"
        f"    return client.chat.completions.create(model={model}, messages=q, max_tokens=5)\n"
    )
    repo = tmp_path / "repo"
    for name, text in {"requirements.txt": "openai==1.40.0\n", "app.py": app, **files}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")
    args = ["run", "--repo", str(repo), "--specs", spec_id, "--dry-run", *mode]
    result = CliRunner().invoke(cli.app, [*args, "--runs-dir", str(tmp_path / "runs")])
    assert result.exit_code == 0, result.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    return run_dir


def last_state(run_dir: Path) -> str:
    lines = (run_dir / "state.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])["to_state"]


@pytest.mark.parametrize(
    "files",
    [EVALS, {**EVALS, ".gitignore": ".patchwright/\n"}],
    ids=["committed", "ignored by git"],
)
def test_model_swap_with_evals_is_a_guided_issue(
    tmp_path: Path, mode: list[str], files: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    run_dir = dry_run(tmp_path, mode, RETIRE, files)
    assert not (run_dir / "pr_body.md").exists()
    assert not (run_dir / "diff.patch").exists()
    assert last_state(run_dir) == "GUIDED_ISSUE"
    issue = (run_dir / "issue_body.md").read_text(encoding="utf-8")
    assert ".patchwright/evals.yaml" in issue
    assert "app.py:9" in issue
    # Nothing was tested, so nothing may claim a regression.
    for name in ("issue_body.md", "report.md", "state.jsonl"):
        assert "regression" not in (run_dir / name).read_text(encoding="utf-8").lower()


def test_model_swap_without_evals_stays_a_draft_pr(tmp_path: Path, mode: list[str]) -> None:
    run_dir = dry_run(tmp_path, mode, RETIRE, {".patchwright/other.yaml": "x: 1\n"})
    assert "[DRAFT]" in (run_dir / "pr_body.md").read_text(encoding="utf-8").splitlines()[0]
    assert not (run_dir / "issue_body.md").exists()


def test_evals_do_not_stop_a_deterministic_change(tmp_path: Path) -> None:
    run_dir = dry_run(tmp_path, [], MAX_TOKENS, EVALS)
    assert "[DRAFT]" not in (run_dir / "pr_body.md").read_text(encoding="utf-8")
    assert not (run_dir / "issue_body.md").exists()


def test_the_issue_for_an_untraceable_model_also_mentions_the_evals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    run_dir = dry_run(tmp_path, [], RETIRE, EVALS, model='os.environ["MODEL"]')
    issue = (run_dir / "issue_body.md").read_text(encoding="utf-8")
    assert "confidence/determinism gates" in issue
    assert ".patchwright/evals.yaml" in issue
