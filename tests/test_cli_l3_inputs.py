"""`run --full-verify` really gives L3 the recordings and the final gate the eval hook.

Each test here fails if the matching line is removed from cli.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from patchwright import cli
from patchwright.schemas import StaleMockDiagnosis, ToolResult, ToolStatus
from patchwright.verify.env_prep import Environments
from patchwright.verify.l1_static import L1Result
from patchwright.verify.l2 import L2Result
from tests.test_l3_hardening import (
    INVOICE,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)
from tests.test_phase2_e2e_o01_o05 import _git

RETIRE = "openai-model-retire-gpt-4-0613"
APPS = {
    INVOICE: (
        "stripe==10.0.0",
        (
            "import stripe\n\n\ndef bill(c):\n"
            '    return stripe.Invoice.create(customer=c, billing="send_invoice")\n'
        ),
    ),
    RETIRE: (
        "openai==1.40.0",
        (
            "from openai import OpenAI\n\nclient = OpenAI()\n\n\ndef ask(q):\n"
            '    return client.chat.completions.create(model="gpt-4-0613", messages=q)\n'
        ),
    ),
}


class Outcome:
    def __init__(self, run_dir: Path, output: str) -> None:
        self.run_dir, self.output = run_dir, output
        self.report = self.read("verification_report.json")
        self.l3 = self.read("l3_result.json")

    def read(self, name: str) -> dict[str, Any]:
        return json.loads((self.run_dir / name).read_text(encoding="utf-8"))


def full_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    python: Path,
    spec_id: str,
    recorder: Any,
) -> Outcome:
    """The real CLI with a real L3. Only environments, L1, L2 and Docker are replaced."""
    pin, source = APPS[spec_id]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(source, encoding="utf-8")
    requirements = repo / "requirements.txt"
    requirements.write_text(f"{pin}\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")

    ok = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    none = StaleMockDiagnosis(classification="NONE", explanation="-")
    envs = Environments(python, python, "1", "2", [], requirements, requirements)
    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)
    monkeypatch.setattr(cli, "run_l1", lambda *a: L1Result(ruff=ok, types=ok, legacy_symbols=ok))
    monkeypatch.setattr(
        cli,
        "run_l2",
        lambda *a: L2Result(status="L2_PASS", base_tests=ok, patched_tests=ok, stale_mock=none),
    )
    monkeypatch.setattr(cli, "collect_recorded_requests", recorder)
    args = ["run", "--repo", str(repo), "--specs", spec_id, "--dry-run", "--full-verify"]
    outcome = CliRunner().invoke(cli.app, [*args, "--runs-dir", str(tmp_path / "runs")])
    assert outcome.exit_code == 0, outcome.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    return Outcome(run_dir, outcome.output)


def request(body: dict[str, str]) -> dict[str, Any]:
    url = "https://api.stripe.com/v1/invoices"
    return {"method": "POST", "url": url, "body": body, "encoding": "form"}


GOOD = request({"customer": "c", "collection_method": "send_invoice"})
BAD = request({"customer": "c", "billing": "send_invoice"})


def test_the_recorder_runs_on_the_patched_repo_and_l3_gets_what_it_saw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    calls = []

    def recorder(patched_repo: Path, run_dir: Path) -> tuple[list[dict], list[str]]:
        calls.append(((patched_repo / "app.py").read_text(encoding="utf-8"), run_dir))
        return [GOOD], []

    outcome = full_verify(tmp_path, monkeypatch, stripe_py, INVOICE, recorder)
    ((patched_source, run_dir),) = calls
    assert "collection_method" in patched_source
    assert run_dir == outcome.run_dir
    assert outcome.l3["recorded_http_count"] == 1
    assert outcome.report["verdict"] == "PASS"


def test_a_bad_recording_blocks_the_pull_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    outcome = full_verify(tmp_path, monkeypatch, stripe_py, INVOICE, lambda *a: ([BAD], []))
    assert outcome.report["verdict"] == "FAIL_CLOSED"
    assert (outcome.run_dir / "issue_body.md").exists()
    assert not (outcome.run_dir / "pr_body.md").exists()


@pytest.mark.parametrize("warnings", [[], ["the recorder crashed"]])
def test_l3_is_told_whether_the_recorder_finished(
    warnings: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stripe_py: Path,  # noqa: F811
) -> None:
    told = []
    real = cli.run_l3
    monkeypatch.setattr(cli, "run_l3", lambda **kw: told.append(kw) or real(**kw))
    outcome = full_verify(tmp_path, monkeypatch, stripe_py, INVOICE, lambda *a: ([GOOD], warnings))
    assert [kw["recordings_complete"] for kw in told] == [not warnings]
    assert outcome.l3["warnings"] == warnings


def test_the_eval_hook_decides_the_verdict_of_a_model_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    openai_py: Path,  # noqa: F811
) -> None:
    outcome = full_verify(tmp_path, monkeypatch, openai_py, RETIRE, lambda *a: ([], []))
    assert outcome.report["nondeterminism_eval"]["status"] == "UNVERIFIED"
    assert outcome.report["verdict"] == "PASS_DRAFT_ONLY"
    assert "[DRAFT]" in outcome.output + (outcome.run_dir / "pr_body.md").read_text("utf-8")
