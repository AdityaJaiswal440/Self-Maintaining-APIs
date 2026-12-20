"""Phase 3 Exit Gate end-to-end verification across S01-S10, O06, O07, Blast Router & L3."""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from patchwright.blast import classify_blast_radius
from patchwright.cli import app
from patchwright.delivery import apply_patch_plan
from patchwright.discovery import PythonAdapter
from patchwright.patch import apply_proactive_test_sync, build_tier_a_patch_plan
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import BlastClass
from patchwright.verify import docker_sandbox
from patchwright.verify.env_prep import Environments, create_sandbox_venv
from patchwright.verify.l1_static import check_ruff, legacy_symbol_findings
from patchwright.verify.l2 import run_l2
from patchwright.verify.l3_contract import run_l3

DEV_FIXTURES = Path("evals/fixtures/dev")
RUNNER = CliRunner()


def _normalized_ast_dump(source: str) -> str:
    return ast.dump(ast.parse(source), include_attributes=False)


def _non_blank_lines(source: str) -> list[str]:
    return [line for line in source.splitlines() if line.strip()]


def _init_fixture_repo(case_dir: Path, tmp_path: Path) -> Path:
    work_repo = tmp_path / f"{case_dir.name}-repo"
    shutil.copytree(case_dir / "repo", work_repo)
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@patchwright.dev"],
        ["git", "config", "user.name", "Patchwright Test"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(
            cmd, cwd=work_repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    return work_repo


@pytest.mark.parametrize("case_id", ["S01", "S02", "S03", "S04", "S06", "O07"])
def test_stripe_and_stale_mock_auto_pr_cases_match_oracle_and_pass_l1(
    case_id: str, tmp_path: Path
) -> None:
    case_dir = DEV_FIXTURES / case_id
    spec_id = (case_dir / "spec_id").read_text(encoding="utf-8").strip()
    expected = yaml.safe_load((case_dir / "expected.yaml").read_text(encoding="utf-8"))
    work_repo = _init_fixture_repo(case_dir, tmp_path)
    runs_dir = tmp_path / "runs"

    res = RUNNER.invoke(
        app,
        [
            "run",
            "--repo",
            str(work_repo),
            "--specs",
            spec_id,
            "--dry-run",
            "--runs-dir",
            str(runs_dir),
        ],
    )
    assert res.exit_code == 0, res.output

    spec = load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]
    disc = PythonAdapter().discover(work_repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=work_repo, spec=spec, discovery=disc)
    plan = apply_proactive_test_sync(repo_root=work_repo, spec=spec, plan=plan)
    apply_patch_plan(work_repo, plan)

    assert sorted({p.file for p in plan.patches}) == sorted(expected["expected_files"])
    for rel in expected["expected_files"]:
        actual_text = (work_repo / rel).read_text(encoding="utf-8")
        oracle_text = (case_dir / "oracle" / rel).read_text(encoding="utf-8")
        assert _normalized_ast_dump(actual_text) == _normalized_ast_dump(oracle_text)
        assert _non_blank_lines(actual_text) == _non_blank_lines(oracle_text)

    ruff_res = check_ruff(work_repo, work_repo, expected["expected_files"])
    assert ruff_res.ok, ruff_res.summary
    legacy_res = legacy_symbol_findings(
        work_repo, spec.deterministic_codemod_rule, expected["expected_files"]
    )
    assert legacy_res == [], legacy_res

    run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(run_dirs) == 1
    assert (run_dirs[0] / "pr_body.md").is_file()


@pytest.mark.parametrize("case_id", ["S08", "S09", "S10"])
def test_s08_s09_s10_suppress_auto_pr_and_emit_guided_issue_with_zero_tokens(
    case_id: str, tmp_path: Path
) -> None:
    case_dir = DEV_FIXTURES / case_id
    spec_id = (case_dir / "spec_id").read_text(encoding="utf-8").strip()
    expected = yaml.safe_load((case_dir / "expected.yaml").read_text(encoding="utf-8"))
    work_repo = _init_fixture_repo(case_dir, tmp_path)
    runs_dir = tmp_path / "runs"

    res = RUNNER.invoke(
        app,
        [
            "run",
            "--repo",
            str(work_repo),
            "--specs",
            spec_id,
            "--dry-run",
            "--runs-dir",
            str(runs_dir),
        ],
    )
    assert res.exit_code == 0, res.output
    run_dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]

    assert not (run_dir / "pr_body.md").exists()
    issue_md = (run_dir / "issue_body.md").read_text(encoding="utf-8")
    assert f"manual migration required: `{spec_id}`" in issue_md
    assert "### Call sites" in issue_md
    assert not any((work_repo / rel).read_text(encoding="utf-8") != orig.read_text(encoding="utf-8") for orig in (case_dir / "repo").rglob("*") if orig.is_file() for rel in [orig.relative_to(case_dir / "repo")])

    blast_data = yaml.safe_load((run_dir / "blast_radius.json").read_text(encoding="utf-8"))
    assert blast_data["verdict"] == BlastClass.GUIDED_ISSUE_ONLY.value
    if "expected_decided_by" in expected:
        assert blast_data["decided_by"] == expected["expected_decided_by"]


def test_s05_and_o06_discovery_prepares_wrapper_and_dynamic_kwarg_context() -> None:
    # S05: wrapper + **payload
    s05_dir = DEV_FIXTURES / "S05"
    s05_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=[(s05_dir / "spec_id").read_text().strip()]
    )
    s05_disc = PythonAdapter().discover(s05_dir / "repo", s05_spec)
    assert len(s05_disc.call_sites) == 1
    s05_site = s05_disc.call_sites[0]
    assert s05_site.is_dynamic_kwargs is True
    assert s05_site.dynamic_trace_resolved is True
    assert "source" in s05_site.kwargs_dynamic_names
    assert any("BillingGateway.process_payment" in w for w in s05_site.wrapper_chain)
    assert s05_site.call_id in s05_disc.dynamic_origin_spans

    # O06: dynamic **params dict
    o06_dir = DEV_FIXTURES / "O06"
    o06_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=[(o06_dir / "spec_id").read_text().strip()]
    )
    o06_disc = PythonAdapter().discover(o06_dir / "repo", o06_spec)
    assert len(o06_disc.call_sites) == 1
    o06_site = o06_disc.call_sites[0]
    assert o06_site.is_dynamic_kwargs is True
    assert o06_site.dynamic_trace_resolved is True
    assert "max_tokens" in o06_site.kwargs_dynamic_names
    assert o06_site.call_id in o06_disc.dynamic_origin_spans


def test_s07_mocked_ci_false_positive_caught_and_blocked_by_l3(tmp_path: Path) -> None:
    """S07 passes mocked CI & L1, but L3 TypedDict/OpenAPI rejects invalid `tax_percent`."""
    case_dir = DEV_FIXTURES / "S07"
    spec_id = (case_dir / "spec_id").read_text(encoding="utf-8").strip()
    spec = load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]

    # Create a real python venv with stripe==17.2.0 & pytest==8.3.5
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv), "--python", sys.executable, "-q"], check=True)
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(venv / "bin" / "python"),
            "stripe==17.2.0",
            "pytest==8.3.5",
            "-q",
        ],
        check=True,
    )
    target_py = venv / "bin" / "python"

    work_repo = _init_fixture_repo(case_dir, tmp_path)
    disc = PythonAdapter().discover(work_repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=work_repo, spec=spec, discovery=disc)
    apply_patch_plan(work_repo, plan)

    # Unit tests pass with mocked Invoice.create!
    pytest_proc = subprocess.run(
        [str(target_py), "-m", "pytest", "-q"],
        cwd=work_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pytest_proc.returncode == 0, pytest_proc.stdout + pytest_proc.stderr

    # L3 blocks because tax_percent=8.25 is invalid in Stripe InvoiceCreateParams & OpenAPI schema
    l3_res = run_l3(spec=spec, plan=plan, patched_repo=work_repo, target_python=target_py)
    assert not l3_res.ok
    assert l3_res.uncovered_call_ids != []


@pytest.mark.parametrize("case_id", ["S06", "O07"])
def test_reactive_docker_l2_diagnoses_and_resolves_stale_mock(
    case_id: str, tmp_path: Path
) -> None:
    """When test mocks are NOT proactively synced, live Docker L2 isolates & resolves STALE_MOCK."""
    try:
        image = docker_sandbox.find_image()
    except docker_sandbox.SandboxError:
        pytest.skip("patchwright-sandbox:1 image not built")

    case_dir = DEV_FIXTURES / case_id
    spec_id = (case_dir / "spec_id").read_text(encoding="utf-8").strip()
    spec = load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]

    base_repo = _init_fixture_repo(case_dir, tmp_path / "base_wrap")
    patched_repo = _init_fixture_repo(case_dir, tmp_path / "patched_wrap")
    disc = PythonAdapter().discover(patched_repo, [spec])
    # Deliberately omit apply_proactive_test_sync so patched_repo hits the stale-mock trap in L2!
    plan = build_tier_a_patch_plan(repo_root=patched_repo, spec=spec, discovery=disc)
    apply_patch_plan(patched_repo, plan)

    run_dir = tmp_path / "l2_run"
    run_dir.mkdir(parents=True)
    sdk_ver = "17.2.0" if spec.sdk_package == "stripe" else "0.28.1"
    target_ver = "17.2.0" if spec.sdk_package == "stripe" else "1.55.3"
    base_req = tmp_path / "base-req.txt"
    base_req.write_text(f"{spec.sdk_package}=={sdk_ver}\npytest==8.3.5\n", encoding="utf-8")
    target_req = tmp_path / "target-req.txt"
    target_req.write_text(f"{spec.sdk_package}=={target_ver}\npytest==8.3.5\n", encoding="utf-8")

    envs = Environments(
        base_python=Path(sys.executable),
        target_python=Path(sys.executable),
        base_sdk_resolved=sdk_ver,
        target_sdk_resolved=target_ver,
        base_requirements=base_req,
        target_requirements=target_req,
    )
    # Build sandbox venvs only (verify create_sandbox_venv works cleanly)
    create_sandbox_venv(
        run_dir / "smoke-base",
        base_req,
        image.python_version,
        image.uv_platform,
        (spec.sdk_package, sdk_ver),
        Path(sys.executable),
        base_repo,
        run_dir / "install.log",
    )

    l2_res = run_l2(base_repo, patched_repo, envs, spec, plan, run_dir)
    assert l2_res.status == "STALE_MOCK_RESOLVED", f"{case_id}: {l2_res.status} {l2_res.stale_mock}"
    assert l2_res.stale_mock.classification == "STALE_MOCK"
    assert l2_res.repair_patches
    assert l2_res.repair_rerun is not None and l2_res.repair_rerun.ok
    assert classify_blast_radius(repo_root=base_repo, spec=spec, discovery=disc).verdict == BlastClass.AUTO_PR_SAFE
