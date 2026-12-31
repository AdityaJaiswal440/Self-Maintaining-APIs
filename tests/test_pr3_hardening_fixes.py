"""Regression tests for PR #3 hardening fixes against ARCHITECTURE.md."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

from patchwright.delivery import (
    GitDeliveryError,
    apply_patch_plan,
    render_pr_body,
    worktree_session,
)
from patchwright.discovery import PythonAdapter
from patchwright.patch import build_tier_a_patch_plan
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import FilePatch, PatchPlan, PatchRole
from patchwright.verify.l3 import run_l3


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_pr_body_warns_about_required_sdk_upgrade_and_stripe_range() -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-client-migration"]
    )[0]
    assert spec.target_sdk_range == ">=12.5.0"

    plan = PatchPlan(
        plan_id="p1",
        spec_id=spec.spec_id,
        call_ids=[],
        authorized_spans=[],
        patches=[
            FilePatch(
                file="app.py",
                kind="libcst_transform",
                rule_id="st-cli-002",
                role=PatchRole.CALL_SITE,
                tier="A_deterministic",
            )
        ],
        token_budget_in=0,
        token_budget_out=0,
    )
    body = render_pr_body(
        spec=spec,
        plan=plan,
        run_id="r1",
        idem_key="k1",
        detected_version="10.12.0",
    )
    assert "**SDK version:** this code needs `stripe>=12.5.0`." in body
    assert "This PR does not change your pin, `stripe==10.12.0`." in body


def test_all_openai_error_imports_and_attributes_are_renamed(tmp_path: Path) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    src = (
        "import openai\n"
        "from openai.error import (\n"
        "    OpenAIError,\n"
        "    APIError,\n"
        "    APIConnectionError,\n"
        "    AuthenticationError,\n"
        "    PermissionError,\n"
        "    InvalidRequestError,\n"
        "    Timeout,\n"
        "    ServiceUnavailableError,\n"
        ")\n\n"
        "def call_api():\n"
        "    try:\n"
        '        return openai.ChatCompletion.create(model="gpt-4o", messages=[])\n'
        "    except (\n"
        "        openai.error.OpenAIError,\n"
        "        openai.error.APIError,\n"
        "        openai.error.APIConnectionError,\n"
        "        openai.error.AuthenticationError,\n"
        "        openai.error.PermissionError,\n"
        "        openai.error.InvalidRequestError,\n"
        "        openai.error.Timeout,\n"
        "        openai.error.ServiceUnavailableError,\n"
        "    ) as exc:\n"
        "        return str(exc)\n"
    )
    (tmp_path / "errors.py").write_text(src, encoding="utf-8")
    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    apply_patch_plan(tmp_path, plan)
    patched = (tmp_path / "errors.py").read_text(encoding="utf-8")

    assert "openai.error" not in patched
    for new_name in (
        "OpenAIError",
        "APIError",
        "APIConnectionError",
        "AuthenticationError",
        "PermissionDeniedError",
        "BadRequestError",
        "APITimeoutError",
        "InternalServerError",
    ):
        assert new_name in patched


def test_stripe_request_options_move_into_options_dict(tmp_path: Path) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-client-migration"]
    )[0]
    (tmp_path / "customers.py").write_text(
        'import os\nimport stripe\n\nstripe.api_key = os.environ["STRIPE_SECRET_KEY"]\n\n'
        "def make(email: str, uid: str, acct: str):\n"
        '    return stripe.Customer.create(email=email, idempotency_key=f"k-{uid}", stripe_account=acct)\n',
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    apply_patch_plan(tmp_path, plan)
    patched = (tmp_path / "customers.py").read_text(encoding="utf-8")

    assert 'params={"email": email}' in patched
    assert 'options={"idempotency_key": f"k-{uid}", "stripe_account": acct}' in patched


def test_existing_client_with_global_api_key_is_skipped_not_clobbered(tmp_path: Path) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-client-migration"]
    )[0]
    (tmp_path / "customers.py").write_text(
        "import os\nimport stripe\nfrom stripe import StripeClient\n\n"
        'stripe.api_key = os.environ["STRIPE_SECRET_KEY"]\n'
        'client = StripeClient(os.environ["STRIPE_REPORTING_KEY"])\n\n'
        "def create_customer(email: str):\n"
        "    return stripe.Customer.create(email=email)\n",
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    assert plan.patches == []


def test_engine_carries_module_settings_into_client_and_l3_blocks_if_left_behind(
    tmp_path: Path,
) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-client-migration"]
    )[0]
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv), "--python", sys.executable, "-q"], check=True)
    py = venv / "bin" / "python"
    subprocess.run(["uv", "pip", "install", "--python", str(py), "stripe==17.2.0", "-q"], check=True)

    # 1. Fixed Tier-A engine carries stripe.api_version & stripe.max_network_retries into StripeClient
    repo = tmp_path / "repo"
    repo.mkdir()
    src = (
        "import os\nimport stripe\n\n"
        'stripe.api_key = os.environ["STRIPE_SECRET_KEY"]\n'
        'stripe.api_version = "2023-10-16"\n'
        "stripe.max_network_retries = 3\n\n"
        "def create_customer(email: str):\n"
        "    return stripe.Customer.create(email=email)\n"
    )
    (repo / "customers.py").write_text(src, encoding="utf-8")
    disc = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
    apply_patch_plan(repo, plan)
    patched = (repo / "customers.py").read_text(encoding="utf-8")
    assert 'stripe_version="2023-10-16"' in patched
    assert "max_network_retries=3" in patched
    res = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=py)
    assert res.ok, [c for c in res.checks if not c.ok]

    # 2. L3 still fails closed if a bad patch leaves module settings behind
    from patchwright.patch.diff_utils import unified_diff_git
    from patchwright.schemas import FilePatch, PatchRole

    bad_repo = tmp_path / "bad_repo"
    bad_repo.mkdir()
    bad_src = (
        "import os\nfrom stripe import StripeClient\nimport stripe\n\n"
        'client = StripeClient(api_key=os.environ["STRIPE_SECRET_KEY"])\n'
        'stripe.api_version = "2023-10-16"\n'
        "stripe.max_network_retries = 3\n\n"
        "def create_customer(email: str):\n"
        '    return client.v1.customers.create(params={"email": email})\n'
    )
    (bad_repo / "customers.py").write_text(bad_src, encoding="utf-8")
    bad_plan = plan.model_copy(
        update={
            "patches": [
                FilePatch(
                    file="customers.py",
                    kind="libcst_transform",
                    rule_id="sim-lost-settings",
                    hunks=[unified_diff_git("customers.py", src, bad_src)],
                    role=PatchRole.CALL_SITE,
                    tier="A_deterministic",
                )
            ]
        }
    )
    bad_res = run_l3(spec=spec, plan=bad_plan, patched_repo=bad_repo, target_python=py)
    assert not bad_res.ok
    assert any("ignored by the new client" in c.detail for c in bad_res.checks if not c.ok)


def test_expanded_openapi_schemas_allow_valid_params_and_reject_removed() -> None:
    specs = {
        s.spec_id: s for s in load_specs_from_registry(Path("registry/index.json"))
    }
    chat_schema = specs["openai-v1-chat-completions"].contract_schema_delta.request_body_schema
    inv_schema = specs["stripe-invoice-billing-rename"].contract_schema_delta.request_body_schema
    cust_schema = specs["stripe-client-migration"].contract_schema_delta.request_body_schema
    assert chat_schema is not None and inv_schema is not None and cust_schema is not None

    jsonschema.validate(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 300},
        chat_schema,
    )
    jsonschema.validate({"customer": "cus_1", "auto_advance": True}, inv_schema)
    jsonschema.validate({"email": "a@b.com", "phone": "+15551234567"}, cust_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"customer": "cus_1", "billing": "send_invoice"}, inv_schema)


def test_wrapper_with_multiple_callers_retains_high_confidence(tmp_path: Path) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    (tmp_path / "chat.py").write_text(
        "import openai\n\n"
        "def complete(prompt: str):\n"
        '    return openai.ChatCompletion.create(model="gpt-4", messages=[{"role": "user", "content": prompt}])\n\n'
        "def summarize(text: str):\n"
        "    return complete(text)\n\n"
        "def translate(text: str):\n"
        "    return complete(text)\n",
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(tmp_path, [spec])
    assert len(disc.call_sites) == 1
    assert disc.call_sites[0].confidence >= 0.80


def test_concurrent_worktree_session_is_rejected_without_clobbering(tmp_path: Path) -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".patchwright/\n", encoding="utf-8")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    with worktree_session(repo, spec) as (wt, _, _):
        assert wt.is_dir()
        with pytest.raises(GitDeliveryError, match="already using worktree"), worktree_session(
            repo, spec
        ):
            pass
        assert wt.is_dir()
