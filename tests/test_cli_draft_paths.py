"""A nondeterministic migration (a model swap) is a draft PR on every path that writes a PR body."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchwright.cli import app
from patchwright.delivery import render_pr_body
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import PatchPlan
from tests.test_phase2_e2e_o01_o05 import _git

RETIRE = "openai-model-retire-gpt-4-0613"
MAX_TOKENS = "openai-max-completion-tokens"


def plain_dry_run(tmp_path: Path, spec_id: str) -> tuple[str, str, str]:
    """(PR body, run report, console output) of `run --dry-run` without --full-verify."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("openai==1.40.0\n", encoding="utf-8")
    (repo / "app.py").write_text(
        "from openai import OpenAI\n\nclient = OpenAI()\n\n\ndef ask(q):\n"
        '    return client.chat.completions.create(model="gpt-4-0613", messages=q, max_tokens=5)\n',
        encoding="utf-8",
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")
    args = ["run", "--repo", str(repo), "--specs", spec_id, "--dry-run"]
    result = CliRunner().invoke(app, [*args, "--runs-dir", str(tmp_path / "runs")])
    assert result.exit_code == 0, result.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    body = (run_dir / "pr_body.md").read_text(encoding="utf-8")
    return body, (run_dir / "report.md").read_text(encoding="utf-8"), result.output


def test_plain_dry_run_of_a_model_swap_is_a_draft(tmp_path: Path) -> None:
    body, report, output = plain_dry_run(tmp_path, RETIRE)
    assert "[DRAFT]" in body.splitlines()[0]
    assert "| Eval hook | Non-determinism | UNVERIFIED |" in body
    assert "draft" in report.lower() and "draft" in output.lower()


def test_plain_dry_run_of_a_deterministic_change_is_not_a_draft(tmp_path: Path) -> None:
    body, _, _ = plain_dry_run(tmp_path, MAX_TOKENS)
    assert "[DRAFT]" not in body
    assert "| Eval hook | Non-determinism | NOT_APPLICABLE |" in body


@pytest.mark.parametrize(
    ("spec_id", "eval_status", "draft"),
    [
        (RETIRE, "NOT_APPLICABLE", True),  # a caller that forgot the eval hook
        (RETIRE, "UNVERIFIED", True),
        (RETIRE, "PASSED", False),
        (MAX_TOKENS, "NOT_APPLICABLE", False),
    ],
)
def test_pr_body_cannot_forget_the_draft_label(spec_id: str, eval_status: str, draft: bool) -> None:
    spec = load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]
    plan = PatchPlan(
        plan_id="p", spec_id=spec_id, call_ids=[], authorized_spans=[], patches=[],
        token_budget_in=0, token_budget_out=0,
    )  # fmt: skip
    body = render_pr_body(
        spec=spec, plan=plan, run_id="r", idem_key="k", is_draft=False, eval_status=eval_status
    )
    assert ("[DRAFT]" in body.splitlines()[0]) is draft
    if draft:
        assert "| Eval hook | Non-determinism | UNVERIFIED |" in body
