"""Tests for patchwright_recorder offline HTTP plugin and L3 contract/TypedDict/schema checks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from patchwright.discovery import PythonAdapter
from patchwright.patch import build_tier_a_patch_plan
from patchwright.recorder_plugin.patchwright_recorder import read_recorded_requests
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import (
    ContractCheck,
    EvalHookResult,
    StaleMockDiagnosis,
    ToolResult,
    ToolStatus,
)
from patchwright.verify import docker_sandbox
from patchwright.verify.env_prep import create_sandbox_venv
from patchwright.verify.l2 import L2Result
from patchwright.verify.l3_contract import (
    L3Result,
    build_verification_report,
    run_l3,
    run_recorded_http_in_sandbox,
)


def _make_stripe_venv(tmp_path: Path) -> Path:
    req = tmp_path / "stripe-req.txt"
    req.write_text("stripe==17.2.0\n", encoding="utf-8")
    venv = tmp_path / "stripe-venv"
    subprocess.run(["uv", "venv", str(venv), "--python", sys.executable, "-q"], check=True)
    subprocess.run(
        ["uv", "pip", "install", "--python", str(venv / "bin" / "python"), "-r", str(req), "-q"],
        check=True,
    )
    return venv / "bin" / "python"


def test_l3_stripe_typed_dict_and_s07_mocked_ci_trap(tmp_path: Path) -> None:
    stripe_py = _make_stripe_venv(tmp_path)
    inv_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-invoice-billing-rename"]
    )[0]

    # Case A: Clean migrated Invoice.create -> PASS
    clean_repo = tmp_path / "clean"
    clean_repo.mkdir()
    (clean_repo / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_123", collection_method="charge_automatically")\n',
        encoding="utf-8",
    )
    (clean_repo / "billing_old.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_123", billing="charge_automatically")\n',
        encoding="utf-8",
    )
    # Build plan from pre-patch file pointing at clean billing.py copy
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    (repo_a / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_123", billing="charge_automatically")\n',
        encoding="utf-8",
    )
    disc_a = PythonAdapter().discover(repo_a, [inv_spec])
    plan_a = build_tier_a_patch_plan(repo_root=repo_a, spec=inv_spec, discovery=disc_a)
    # Overwrite billing.py with migrated code directly
    (repo_a / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_123", collection_method="charge_automatically")\n',
        encoding="utf-8",
    )

    l3_clean = run_l3(spec=inv_spec, plan=plan_a, patched_repo=repo_a, target_python=stripe_py)
    assert l3_clean.ok, l3_clean.checks
    assert l3_clean.uncovered_call_ids == []
    methods = {c.method for c in l3_clean.checks}
    assert {"sdk_signature", "typed_dict_params", "openapi_request"} <= methods

    # Case B (S07): Mocked CI passes, but unknown deprecated param `tax_percent` remains -> L3 BLOCKS
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()
    (repo_b / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_123", billing="charge_automatically", tax_percent=8.25)\n',
        encoding="utf-8",
    )
    disc_b = PythonAdapter().discover(repo_b, [inv_spec])
    plan_b = build_tier_a_patch_plan(repo_root=repo_b, spec=inv_spec, discovery=disc_b)
    (repo_b / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_123", collection_method="charge_automatically", tax_percent=8.25)\n',
        encoding="utf-8",
    )
    l3_bad = run_l3(spec=inv_spec, plan=plan_b, patched_repo=repo_b, target_python=stripe_py)
    assert not l3_bad.ok
    assert l3_bad.uncovered_call_ids != []
    assert any(not c.ok and c.method == "typed_dict_params" for c in l3_bad.checks)
    assert any(not c.ok and c.method == "openapi_request" for c in l3_bad.checks)


def test_l3_stripe_client_v1_params_dict_validation(tmp_path: Path) -> None:
    stripe_py = _make_stripe_venv(tmp_path)
    cli_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-client-migration"]
    )[0]
    repo = tmp_path / "repo_cli"
    repo.mkdir()
    (repo / "customers.py").write_text(
        'import os\nimport stripe\n\nstripe.api_key = os.environ["KEY"]\nstripe.Customer.create(email="ada@example.com", name="Ada")\n',
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(repo, [cli_spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=cli_spec, discovery=disc)
    (repo / "customers.py").write_text(
        'import os\nfrom stripe import StripeClient\n\nclient = StripeClient(api_key=os.environ["KEY"])\nclient.v1.customers.create(params={"email": "ada@example.com", "name": "Ada"})\n',
        encoding="utf-8",
    )
    l3 = run_l3(spec=cli_spec, plan=plan, patched_repo=repo, target_python=stripe_py)
    assert l3.ok, l3.checks
    assert any(c.ok and c.method == "typed_dict_params" for c in l3.checks)


def test_build_verification_report_gates_base_broken_and_eval_hook() -> None:
    ok_tool = ToolResult(tool="ruff", status=ToolStatus.PASS, ok=True)
    l2_base_broken = L2Result(
        status="BASE_BROKEN",
        base_tests=ToolResult(tool="pytest", status=ToolStatus.BASE_BROKEN, ok=False, summary="db down"),
        patched_tests=ToolResult(tool="pytest", status=ToolStatus.FAIL, ok=False, summary="db down"),
        stale_mock=StaleMockDiagnosis(classification="NONE", explanation="base broken"),
    )
    l3_ok = L3Result(
        checks=[
            ContractCheck(
                call_id="c1",
                method="openapi_request",
                ok=True,
                detail="valid",
            )
        ],
        uncovered_call_ids=[],
    )
    report_pass = build_verification_report(
        base_sdk_resolved="10.0.0",
        target_sdk_resolved="17.2.0",
        l1_ruff=ok_tool,
        l1_types=ok_tool,
        l2=l2_base_broken,
        l3=l3_ok,
        nondeterminism_eval=EvalHookResult(status="NOT_APPLICABLE"),
    )
    assert report_pass.verdict == "PASS"

    report_draft = build_verification_report(
        base_sdk_resolved="1.0.0",
        target_sdk_resolved="1.50.0",
        l1_ruff=ok_tool,
        l1_types=ok_tool,
        l2=L2Result(
            status="L2_PASS",
            base_tests=ok_tool,
            patched_tests=ok_tool,
            stale_mock=StaleMockDiagnosis(classification="NONE"),
        ),
        l3=l3_ok,
        nondeterminism_eval=EvalHookResult(status="UNVERIFIED"),
    )
    assert report_draft.verdict == "PASS_DRAFT_ONLY"

    l3_fail = L3Result(checks=[], uncovered_call_ids=["c1"])
    report_fail = build_verification_report(
        base_sdk_resolved="10.0.0",
        target_sdk_resolved="17.2.0",
        l1_ruff=ok_tool,
        l1_types=ok_tool,
        l2=l2_base_broken,
        l3=l3_fail,
    )
    assert report_fail.verdict == "FAIL_CLOSED"


def test_patchwright_recorder_captures_offline_http_and_validates_in_l3(
    tmp_path: Path, monkeypatch
) -> None:
    inv_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-invoice-billing-rename"]
    )[0]
    test_repo = tmp_path / "rec_repo"
    test_repo.mkdir()
    (test_repo / "app.py").write_text(
        'import requests\n\ndef create_inv():\n    return requests.post("https://api.stripe.com/v1/invoices", json={"customer": "cus_1", "collection_method": "send_invoice"}, headers={"Authorization": "Bearer sk_secret"})\n',
        encoding="utf-8",
    )
    (test_repo / "test_app.py").write_text(
        'import app\n\ndef test_create():\n    r = app.create_inv()\n    assert r.status_code == 200\n',
        encoding="utf-8",
    )
    jsonl_out = tmp_path / "rec.jsonl"
    monkeypatch.setenv("PATCHWRIGHT_RECORDER_STUB", "1")
    monkeypatch.setenv("PATCHWRIGHT_RECORDER_OUT", str(jsonl_out))

    plugin_dir = Path("src/patchwright/recorder_plugin").resolve()
    env_pythonpath = f"{plugin_dir}"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "patchwright_recorder"],
        cwd=test_repo,
        env={
            "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
            "PYTHONPATH": env_pythonpath,
            "PATCHWRIGHT_RECORDER_STUB": "1",
            "PATCHWRIGHT_RECORDER_OUT": str(jsonl_out),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    entries = read_recorded_requests(jsonl_out)
    assert len(entries) == 1
    assert entries[0]["headers"]["Authorization"] == "<REDACTED>"

    stripe_py = _make_stripe_venv(tmp_path)
    repo_dummy = tmp_path / "dummy"
    repo_dummy.mkdir()
    (repo_dummy / "billing.py").write_text(
        'import stripe\nstripe.Invoice.create(customer="cus_1", billing="send_invoice")\n',
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(repo_dummy, [inv_spec])
    plan = build_tier_a_patch_plan(repo_root=repo_dummy, spec=inv_spec, discovery=disc)
    (repo_dummy / "billing.py").write_text(
        'import stripe\nstripe.Invoice.create(customer="cus_1", collection_method="send_invoice")\n',
        encoding="utf-8",
    )
    l3_rec = run_l3(
        spec=inv_spec,
        plan=plan,
        patched_repo=repo_dummy,
        target_python=stripe_py,
        recorded_requests=entries,
    )
    assert l3_rec.ok, l3_rec.checks
    assert l3_rec.recorded_http_count == 1
    assert any(c.method == "recorded_http" and c.ok for c in l3_rec.checks)


def test_live_docker_sandbox_l2_and_recorded_http(tmp_path: Path) -> None:
    """Verify real patchwright-sandbox:1 execution (when Docker daemon + image are available)."""
    try:
        image = docker_sandbox.find_image()
    except docker_sandbox.SandboxError:
        return

    base_repo = tmp_path / "base"
    base_repo.mkdir()
    (base_repo / "requirements.txt").write_text(
        "stripe==17.2.0\npytest==8.3.5\nrequests==2.32.3\n", encoding="utf-8"
    )
    (base_repo / "client.py").write_text(
        'import requests\n\ndef send_req():\n    return requests.post("https://api.stripe.com/v1/invoices", json={"customer": "cus_1", "collection_method": "send_invoice"})\n',
        encoding="utf-8",
    )
    (base_repo / "test_client.py").write_text(
        'import client\n\ndef test_send():\n    r = client.send_req()\n    assert r.status_code == 200\n',
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sb_venv = create_sandbox_venv(
        run_dir / "sandbox-venv",
        base_repo / "requirements.txt",
        image.python_version,
        image.uv_platform,
        ("stripe", "17.2.0"),
        Path(sys.executable),
        base_repo,
        run_dir / "install.log",
    )
    recorded = run_recorded_http_in_sandbox(base_repo, sb_venv, run_dir)
    assert len(recorded) == 1
    assert recorded[0]["body"]["collection_method"] == "send_invoice"
