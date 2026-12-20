"""Tests for git worktree isolation, split commits, idempotency, and template rendering."""

import hashlib
import subprocess
from pathlib import Path

import pytest

from patchwright.delivery import (
    GitDeliveryError,
    apply_patch_plan,
    branch_name_for_spec,
    commit_patch_plan,
    compute_idempotency_key,
    render_digest_issue_body,
    render_guided_issue_body,
    render_pr_body,
    worktree_diff,
    worktree_session,
)
from patchwright.discovery import PythonAdapter
from patchwright.orchestrator import DirtyWorktreeError
from patchwright.patch import apply_proactive_test_sync, build_tier_a_patch_plan
from patchwright.registry import load_specs_from_registry
from patchwright.schemas import FilePatch, PatchPlan, PatchRole, StructuredEdit


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _init_repo_with_legacy_openai(tmp_path: Path) -> Path:
    repo = tmp_path / "app_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "config", "user.email", "dev@example.com")
    (repo / "chat.py").write_text(
        'import openai\n\ndef ask():\n    return openai.ChatCompletion.create(engine="gpt-4", messages=[])\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_chat.py").write_text(
        'from unittest.mock import patch\n\n@patch("openai.ChatCompletion.create")\ndef test_ask(m):\n    m.assert_called_with(engine="gpt-4", messages=[])\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_worktree_applies_split_commits_without_touching_main(tmp_path: Path) -> None:
    repo = _init_repo_with_legacy_openai(tmp_path)
    orig_main_sha = _git(repo, "rev-parse", "main")
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]

    disc = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
    plan = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)

    with worktree_session(repo, spec) as (wt, base_sha, branch):
        assert base_sha == orig_main_sha
        assert branch == "self-maintain/openai/openai-v1-chat-completions"
        modified = apply_patch_plan(wt, plan)
        assert modified == ["chat.py", "tests/test_chat.py"]
        shas = commit_patch_plan(wt, plan)
        assert len(shas) == 2
        log_out = _git(wt, "log", "-n", "2", "--format=%an|%s")
        assert "patchwright[bot]|test(api): sync paired test mocks" in log_out
        assert "patchwright[bot]|fix(api): apply openai-v1-chat-completions migration" in log_out
        diff_txt = worktree_diff(wt, base_sha)
        assert "client.chat.completions.create" in diff_txt

    # Worktree cleaned up and original branch untouched
    assert not (repo / ".patchwright" / "wt" / spec.spec_id).exists()
    assert _git(repo, "rev-parse", "main") == orig_main_sha
    assert _git(repo, "status", "--porcelain") == ""


def test_dirty_tree_aborts_before_worktree(tmp_path: Path) -> None:
    repo = _init_repo_with_legacy_openai(tmp_path)
    (repo / "chat.py").write_text("# dirty\n", encoding="utf-8")
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]

    with pytest.raises(DirtyWorktreeError) as exc_info, worktree_session(repo, spec):
        pass
    assert exc_info.value.exit_code == 4


def test_structured_edit_sha256_verification_and_path_traversal(tmp_path: Path) -> None:
    repo = _init_repo_with_legacy_openai(tmp_path)
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    bad_plan = PatchPlan(
        plan_id="p",
        spec_id=spec.spec_id,
        call_ids=["c1"],
        patches=[
            FilePatch(
                file="../escape.py",
                kind="structured_edit",
                role=PatchRole.CALL_SITE,
                tier="B_llm",
            )
        ],
        token_budget_in=0,
        token_budget_out=0,
    )
    with worktree_session(repo, spec) as (wt, _, _):
        with pytest.raises(GitDeliveryError, match="Unsafe relative path"):
            apply_patch_plan(wt, bad_plan)

        # Wrong sha256 rejected
        stale_plan = PatchPlan(
            plan_id="p2",
            spec_id=spec.spec_id,
            call_ids=["c1"],
            patches=[
                FilePatch(
                    file="chat.py",
                    kind="structured_edit",
                    edits=[
                        StructuredEdit(
                            file="chat.py",
                            start_line=1,
                            end_line=1,
                            old_text_sha256="0" * 64,
                            new_text="from openai import OpenAI",
                            reason="stale test",
                            role=PatchRole.CALL_SITE,
                        )
                    ],
                    role=PatchRole.CALL_SITE,
                    tier="B_llm",
                )
            ],
            token_budget_in=0,
            token_budget_out=0,
        )
        with pytest.raises(GitDeliveryError, match="old_text_sha256 mismatch"):
            apply_patch_plan(wt, stale_plan)

        # Exact sha256 succeeds
        line1_sha = hashlib.sha256(b"import openai\n").hexdigest()
        good_edit = stale_plan.patches[0].edits[0].model_copy(update={"old_text_sha256": line1_sha})
        good_plan = stale_plan.model_copy(
            update={"patches": [stale_plan.patches[0].model_copy(update={"edits": [good_edit]})]}
        )
        assert apply_patch_plan(wt, good_plan) == ["chat.py"]
        assert (wt / "chat.py").read_text().startswith("from openai import OpenAI\n")


def test_idempotency_key_and_template_rendering(tmp_path: Path) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    opt = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-structured-outputs-feature"]
    )[0]

    assert branch_name_for_spec(spec) == "self-maintain/openai/openai-v1-chat-completions"
    k1 = compute_idempotency_key(repo_sha="abc123", spec=spec, config={"dry_run": True})
    k2 = compute_idempotency_key(repo_sha="abc123", spec=spec, config={"dry_run": True})
    k3 = compute_idempotency_key(repo_sha="def456", spec=spec, config={"dry_run": True})
    assert k1 == k2 and k1 != k3 and len(k1) == 12

    plan = PatchPlan(
        plan_id="p",
        spec_id=spec.spec_id,
        call_ids=["c1"],
        patches=[
            FilePatch(
                file="chat.py",
                kind="libcst_transform",
                rule_id="oa-001",
                role=PatchRole.CALL_SITE,
                tier="A_deterministic",
            )
        ],
        token_budget_in=0,
        token_budget_out=0,
    )
    pr_md = render_pr_body(
        spec=spec, plan=plan, run_id="run-1", idem_key=k1, detected_version="0.28.1"
    )
    assert f"<!-- patchwright:key={k1} -->" in pr_md
    assert "`openai==0.28.1`" in pr_md

    issue_md = render_guided_issue_body(
        spec=spec,
        reason="cross-boundary",
        decided_by="spec",
        call_sites=[],
        coupled_surfaces=["webhook"],
        idem_key=k1,
    )
    assert "manual migration required" in issue_md
    assert f"<!-- patchwright:key={k1} -->" in issue_md

    digest_md = render_digest_issue_body(optional_specs=[opt], idem_key=k1)
    assert "openai-structured-outputs-feature" in digest_md
