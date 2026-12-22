"""Model swaps (nondeterministic behaviour) must end as draft PRs."""

from pathlib import Path

from patchwright import cli
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import ContractCheck, StaleMockDiagnosis, ToolResult, ToolStatus
from patchwright.verify.l2 import L2Result
from patchwright.verify.l3_contract import L3Result, build_verification_report


def spec(spec_id: str):
    return load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]


def verdict_for(s) -> str:
    ok = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    l2 = L2Result(
        status="L2_PASS",
        base_tests=ok,
        patched_tests=ok,
        stale_mock=StaleMockDiagnosis(classification="NONE", explanation="-"),
    )
    l3 = L3Result(checks=[ContractCheck(call_id="c", method="sdk_signature", ok=True, detail="")])
    return build_verification_report(
        base_sdk_resolved="1",
        target_sdk_resolved="2",
        l1_ruff=ok,
        l1_types=ok,
        l2=l2,
        l3=l3,
        nondeterminism_eval=cli.eval_hook_for(s),
    ).verdict


def test_model_retirement_swap_is_unverified_and_draft_only() -> None:
    s = spec("openai-model-retire-gpt-4-0613")
    assert s.nondeterministic_behavior
    assert cli.eval_hook_for(s).status == "UNVERIFIED"
    assert verdict_for(s) == "PASS_DRAFT_ONLY"


def test_deterministic_migration_is_not_applicable_and_passes() -> None:
    s = spec("stripe-invoice-billing-rename")
    assert not s.nondeterministic_behavior
    assert cli.eval_hook_for(s).status == "NOT_APPLICABLE"
    assert verdict_for(s) == "PASS"
