"""Tests for Phase 5A.1 live GitHub delivery, idempotency deduplication, and verify --run."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from github import GithubException
from typer.testing import CliRunner

from patchwright import cli
from patchwright.delivery.git_ops import GitDeliveryError
from patchwright.delivery.github import (
    GitHubDeliveryClient,
    extract_idem_key,
    parse_github_repo_slug,
    push_migration_branch,
)
from patchwright.schemas import EvalHookResult, StaleMockDiagnosis, ToolResult, ToolStatus
from patchwright.verify.env_prep import Environments
from patchwright.verify.l1_static import L1Result
from patchwright.verify.l2 import L2Result


class _FakeIssueOrPR:
    def __init__(
        self, number: int, title: str, body: str, html_url: str, *, draft: bool = False
    ) -> None:
        self.number = number
        self.title = title
        self.body = body
        self.html_url = html_url
        self.draft = draft
        self.pull_request = None
        self.comments: list[str] = []
        self.labels: list[str] = []

    def edit(self, *, title: str | None = None, body: str | None = None) -> None:
        if title is not None:
            self.title = title
        if body is not None:
            self.body = body

    def create_issue_comment(self, text: str) -> None:
        self.comments.append(text)

    def create_comment(self, text: str) -> None:
        self.comments.append(text)

    def add_to_labels(self, *labels: str) -> None:
        self.labels.extend(labels)


class _FakeRepo:
    def __init__(self) -> None:
        self.pulls: dict[tuple[str, str], _FakeIssueOrPR] = {}
        self.issues: list[_FakeIssueOrPR] = []
        self._next = 1
        self.transient_failures = 0

    def get_pulls(self, *, state: str, head: str, base: str) -> list[_FakeIssueOrPR]:
        if self.transient_failures > 0:
            self.transient_failures -= 1
            raise GithubException(502, {"message": "Bad Gateway"}, None)
        assert state == "open"
        pr = self.pulls.get((head, base))
        return [pr] if pr is not None else []

    def create_pull(
        self, *, base: str, head: str, title: str, body: str, draft: bool
    ) -> _FakeIssueOrPR:
        num = self._next
        self._next += 1
        pr = _FakeIssueOrPR(
            num, title, body, f"https://github.com/org/repo/pull/{num}", draft=draft
        )
        pr.pull_request = object()
        self.pulls[(f"org:{head}", base)] = pr
        return pr

    def get_issues(self, *, state: str) -> list[_FakeIssueOrPR]:
        assert state == "open"
        return list(self.issues)

    def create_issue(self, *, title: str, body: str) -> _FakeIssueOrPR:
        num = self._next
        self._next += 1
        issue = _FakeIssueOrPR(num, title, body, f"https://github.com/org/repo/issues/{num}")
        self.issues.append(issue)
        return issue


class _FakeGithub:
    def __init__(self, fake_repo: _FakeRepo) -> None:
        self._repo = fake_repo

    def get_repo(self, _slug: str) -> _FakeRepo:
        return self._repo


def _init_repo_with_bare_remote(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("openai==0.28.1\n", encoding="utf-8")
    (repo / "app.py").write_text(
        "import openai\nopenai.api_key = 'k'\n"
        "def ask(): return openai.ChatCompletion.create(model='gpt-4', messages=[])\n",
        encoding="utf-8",
    )
    for cmd in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "T"],
        ["config", "user.email", "t@e.com"],
        ["add", "."],
        ["commit", "-qm", "base"],
        ["remote", "add", "origin", str(bare)],
        ["push", "-q", "origin", "main"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    return repo, bare


def test_parse_github_repo_slug_and_extract_idem_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/acme/widget.git"],
        check=True,
    )
    assert parse_github_repo_slug(repo) == "acme/widget"

    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin", "git@github.com:acme/widget2.git"],
        check=True,
    )
    assert parse_github_repo_slug(repo) == "acme/widget2"

    assert extract_idem_key("hello <!-- patchwright:key=abc123def456 -->") == "abc123def456"


def test_deliver_pr_and_issue_idempotency_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = _init_repo_with_bare_remote(tmp_path)
    branch = "self-maintain/openai/openai-v1-chat-completions"
    subprocess.run(["git", "-C", str(repo), "branch", branch, "main"], check=True)

    fake_repo = _FakeRepo()
    fake_repo.transient_failures = 1
    monkeypatch.setattr("patchwright.delivery.github.time.sleep", lambda _: None)
    client = GitHubDeliveryClient(
        token="ghp_test", repo_slug="org/repo", github_client=_FakeGithub(fake_repo)
    )

    body1 = "PR body\n<!-- patchwright:key=aaaa1111bbbb -->\n"
    out1 = client.deliver_pr(
        repo_root=repo,
        branch=branch,
        base_branch="main",
        spec_id="openai-v1-chat-completions",
        title="Migrate openai",
        body=body1,
        idem_key="aaaa1111bbbb",
        draft=True,
    )
    assert out1.action == "created"
    assert out1.draft is True
    assert out1.number == 1

    # Same key -> noop
    out2 = client.deliver_pr(
        repo_root=repo,
        branch=branch,
        base_branch="main",
        spec_id="openai-v1-chat-completions",
        title="Migrate openai",
        body=body1,
        idem_key="aaaa1111bbbb",
        draft=True,
    )
    assert out2.action == "noop"
    assert out2.number == 1

    # Moved base -> updates PR in-place & leaves a refresh comment, never creates PR #2
    body2 = "PR body v2\n<!-- patchwright:key=cccc2222dddd -->\n"
    out3 = client.deliver_pr(
        repo_root=repo,
        branch=branch,
        base_branch="main",
        spec_id="openai-v1-chat-completions",
        title="Migrate openai v2",
        body=body2,
        idem_key="cccc2222dddd",
        draft=True,
    )
    assert out3.action == "updated"
    assert out3.number == 1
    assert len(fake_repo.pulls) == 1
    assert "refreshed" in fake_repo.pulls[(f"org:{branch}", "main")].comments[0].lower()

    # Guided issue + Digest issue deduplication
    gi1 = client.deliver_guided_issue(
        spec_id="stripe-charges-to-payment-intents",
        title="Manual migration `stripe-charges-to-payment-intents`",
        body="details\n<!-- patchwright:key=1111 -->\n",
        idem_key="1111",
    )
    assert gi1.action == "created"
    gi2 = client.deliver_guided_issue(
        spec_id="stripe-charges-to-payment-intents",
        title="Manual migration `stripe-charges-to-payment-intents`",
        body="details\n<!-- patchwright:key=1111 -->\n",
        idem_key="1111",
    )
    assert gi2.action == "noop"
    gi3 = client.deliver_guided_issue(
        spec_id="stripe-charges-to-payment-intents",
        title="Manual migration `stripe-charges-to-payment-intents`",
        body="updated\n<!-- patchwright:key=2222 -->\n",
        idem_key="2222",
    )
    assert gi3.action == "updated"
    assert len(fake_repo.issues) == 1


def test_push_migration_branch_redacts_token_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    monkeypatch.setattr("patchwright.delivery.github.time.sleep", lambda _: None)
    with pytest.raises(GitDeliveryError) as exc:
        push_migration_branch(
            repo, "nonexistent", remote="https://ghp_SECRET@invalid.local/r.git", token="ghp_SECRET"
        )
    assert "ghp_SECRET" not in str(exc.value)


def test_cli_live_mode_and_verify_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _bare = _init_repo_with_bare_remote(tmp_path)
    fake_repo = _FakeRepo()
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_dummy")
    monkeypatch.setattr(
        cli,
        "_create_github_client",
        lambda _repo, _slug: GitHubDeliveryClient(
            token="ghp_dummy", repo_slug="org/repo", github_client=_FakeGithub(fake_repo)
        ),
    )

    ok = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    none = StaleMockDiagnosis(classification="NONE", explanation="-")
    req = repo / "requirements.txt"
    envs = Environments(Path("py"), Path("py"), "0.28.1", "1.55.3", [], req, req)
    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)
    monkeypatch.setattr(cli, "run_l1", lambda *a: L1Result(ruff=ok, types=ok, legacy_symbols=ok))
    monkeypatch.setattr(
        cli,
        "run_l2",
        lambda *a: L2Result(status="L2_PASS", base_tests=ok, patched_tests=ok, stale_mock=none),
    )
    monkeypatch.setattr(cli, "collect_recorded_requests", lambda *a: ([], []))
    monkeypatch.setattr(
        cli,
        "run_l3",
        lambda **kw: SimpleNamespace(
            checks=[
                SimpleNamespace(call_id="c1", method="sdk_signature", ok=True, detail="ok", model_dump=lambda mode="json": {"call_id": "c1", "method": "sdk_signature", "ok": True, "detail": "ok"})
            ],
            uncovered_call_ids=[],
            warnings=[],
            ok=True,
            recorded_http_count=0,
            model_dump=lambda mode="json": {"checks": [], "uncovered_call_ids": [], "warnings": []},
        ),
    )
    # Use real build_verification_report mock return so VerificationReport validates cleanly
    monkeypatch.setattr(
        cli,
        "build_verification_report",
        lambda **_kw: __import__("patchwright.schemas", fromlist=["VerificationReport"]).VerificationReport(
            base_sdk_resolved="0.28.1",
            target_sdk_resolved="1.55.3",
            l1_ruff=ok,
            l1_types=ok,
            l2_base_tests=ok,
            l2_patched_tests=ok,
            l2_stale_mock=none,
            l3_checks=[],
            l3_uncovered_call_ids=[],
            nondeterminism_eval=EvalHookResult(status="NOT_APPLICABLE"),
            verdict="PASS",
            verdict_reasons=[],
            created_at=datetime.now(UTC),
        ),
    )

    runs_dir = tmp_path / "runs"
    res = CliRunner().invoke(
        cli.app,
        [
            "run",
            "--repo",
            str(repo),
            "--registry",
            "registry/index.json",
            "--specs",
            "openai-v1-chat-completions",
            "--repo-slug",
            "org/repo",
            "--runs-dir",
            str(runs_dir),
        ],
    )
    assert res.exit_code == 0, res.output
    (run_dir,) = runs_dir.iterdir()
    delivery = json.loads((run_dir / "delivery.json").read_text(encoding="utf-8"))
    assert delivery["kind"] == "pr"
    assert delivery["action"] == "created"
    assert delivery["number"] == 1
    assert (run_dir / "spec.json").is_file()
    assert (run_dir / "plan.json").is_file()
    assert (run_dir / "run_meta.json").is_file()

    # Now re-verify that exact run ID via `patchwright verify --run <run_id>`!
    ver = CliRunner().invoke(
        cli.app,
        ["verify", "--run", run_dir.name, "--runs-dir", str(runs_dir)],
    )
    assert ver.exit_code == 0, ver.output
    assert "verdict=PASS" in ver.output
    assert (run_dir / "recheck_report.json").is_file()
