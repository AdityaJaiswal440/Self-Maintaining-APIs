"""Tests for Phase 4B.1 SDK dependency manifest pin updates and verification."""

from __future__ import annotations

import subprocess
from pathlib import Path

from typer.testing import CliRunner

from patchwright.cli import app
from patchwright.patch import update_dependency_manifests, verify_dependency_manifests
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import FilePatch, PatchPlan, PatchRole


def _base_plan(spec_id: str) -> PatchPlan:
    return PatchPlan(
        plan_id="p1",
        spec_id=spec_id,
        call_ids=[],
        patches=[
            FilePatch(
                file="app.py",
                kind="libcst_transform",
                rule_id="oa-001",
                hunks=[],
                role=PatchRole.CALL_SITE,
                tier="A_deterministic",
            )
        ],
        token_budget_in=0,
        token_budget_out=0,
    )


def test_updates_requirements_and_pyproject_and_verifies(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("import openai\n", encoding="utf-8")
    (repo / "requirements.txt").write_text(
        "# core deps\nopenai==0.28.1  # legacy pin\nrequests>=2.31.0\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = [\n  "openai<1.0",\n  "rich>=13.0",\n]\n',
        encoding="utf-8",
    )

    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    updated = update_dependency_manifests(
        repo_root=repo, spec=spec, plan=_base_plan(spec.spec_id), target_sdk_resolved="1.55.3"
    )
    patched_files = {p.file: p for p in updated.patches}
    assert "requirements.txt" in patched_files
    assert "pyproject.toml" in patched_files
    assert "openai==1.55.3  # legacy pin" in patched_files["requirements.txt"].hunks[0]
    assert '"openai>=1.0.0"' in patched_files["pyproject.toml"].hunks[0]

    # Write updated content and verify against resolved target
    (repo / "requirements.txt").write_text(
        "# core deps\nopenai==1.55.3  # legacy pin\nrequests>=2.31.0\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = [\n  "openai>=1.0.0",\n  "rich>=13.0",\n]\n',
        encoding="utf-8",
    )
    ok, errs = verify_dependency_manifests(
        patched_repo=repo, spec=spec, target_sdk_resolved="1.55.3"
    )
    assert ok, errs


def test_cli_run_bumps_deps_by_default_and_respects_no_bump_deps(tmp_path: Path) -> None:
    def _init_repo(name: str) -> Path:
        r = tmp_path / name
        r.mkdir()
        (r / "requirements.txt").write_text("openai==0.28.1\n", encoding="utf-8")
        (r / "app.py").write_text(
            "import openai\nopenai.api_key = 'k'\n"
            "def f(): return openai.ChatCompletion.create(model='gpt-4', messages=[])\n",
            encoding="utf-8",
        )
        for cmd in (
            ["init", "-q", "-b", "main"],
            ["config", "user.name", "T"],
            ["config", "user.email", "t@e.com"],
            ["add", "."],
            ["commit", "-qm", "base"],
        ):
            subprocess.run(["git", "-C", str(r), *cmd], check=True)
        return r

    r1 = _init_repo("repo_default")
    res1 = CliRunner().invoke(
        app,
        [
            "run",
            "--repo",
            str(r1),
            "--registry",
            "registry/index.json",
            "--specs",
            "openai-v1-chat-completions",
            "--dry-run",
            "--runs-dir",
            str(tmp_path / "runs1"),
        ],
    )
    assert res1.exit_code == 0, res1.output
    (run1,) = (tmp_path / "runs1").iterdir()
    diff1 = (run1 / "diff.patch").read_text(encoding="utf-8")
    assert "requirements.txt" in diff1
    assert "+openai>=1.0.0" in diff1
    pr1 = (run1 / "pr_body.md").read_text(encoding="utf-8")
    assert "Updated SDK dependency pin(s)" in pr1

    r2 = _init_repo("repo_nobump")
    res2 = CliRunner().invoke(
        app,
        [
            "run",
            "--repo",
            str(r2),
            "--registry",
            "registry/index.json",
            "--specs",
            "openai-v1-chat-completions",
            "--no-bump-deps",
            "--dry-run",
            "--runs-dir",
            str(tmp_path / "runs2"),
        ],
    )
    assert res2.exit_code == 0, res2.output
    (run2,) = (tmp_path / "runs2").iterdir()
    diff2 = (run2 / "diff.patch").read_text(encoding="utf-8")
    assert "requirements.txt" not in diff2
    pr2 = (run2 / "pr_body.md").read_text(encoding="utf-8")
    assert "This PR does not change your pin" in pr2
