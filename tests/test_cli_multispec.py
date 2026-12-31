"""Tests for Phase 4B.2 multi-spec execution and combined optional digest emission."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from patchwright.cli import app


def _init_git(repo: Path) -> None:
    for cmd in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "T"],
        ["config", "user.email", "t@e.com"],
        ["add", "."],
        ["commit", "-qm", "base"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)


def test_multi_spec_and_optional_digest_emit_all_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("openai==0.28.1\nstripe==10.0.0\n", encoding="utf-8")
    (repo / "ai_client.py").write_text(
        "import openai\nopenai.api_key = 'k'\n"
        "def ask(): return openai.ChatCompletion.create(model='gpt-4', messages=[])\n",
        encoding="utf-8",
    )
    (repo / "pay.py").write_text(
        "import stripe\nstripe.api_key = 'sk_test_123'\n"
        "def mk(email): return stripe.Customer.create(email=email)\n",
        encoding="utf-8",
    )
    _init_git(repo)

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--repo",
            str(repo),
            "--registry",
            "registry/index.json",
            "--specs",
            "openai-v1-chat-completions,stripe-client-migration",
            "--include-optional",
            "--dry-run",
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
    )
    assert res.exit_code == 0, res.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    summary = json.loads((run_dir / "specs_summary.json").read_text(encoding="utf-8"))
    assert [row["spec_id"] for row in summary] == [
        "openai-v1-chat-completions",
        "stripe-client-migration",
    ]
    assert (run_dir / "specs" / "openai-v1-chat-completions" / "pr_body.md").is_file()
    assert (run_dir / "specs" / "stripe-client-migration" / "pr_body.md").is_file()


def test_single_mandatory_spec_with_include_optional_also_writes_digest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("openai==1.40.0\n", encoding="utf-8")
    (repo / "ai_client.py").write_text(
        "from openai import OpenAI\nclient = OpenAI()\n"
        "def ask(): return client.chat.completions.create(model='gpt-4o', messages=[], max_tokens=100)\n",
        encoding="utf-8",
    )
    _init_git(repo)

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--repo",
            str(repo),
            "--registry",
            "registry/index.json",
            "--specs",
            "openai-max-completion-tokens,openai-structured-outputs-feature",
            "--include-optional",
            "--dry-run",
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
    )
    assert res.exit_code == 0, res.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    assert (run_dir / "pr_body.md").is_file()
    assert (run_dir / "diff.patch").is_file()
    assert (run_dir / "digest_body.md").is_file()
    assert "openai-structured-outputs-feature" in (run_dir / "digest_body.md").read_text(
        encoding="utf-8"
    )
