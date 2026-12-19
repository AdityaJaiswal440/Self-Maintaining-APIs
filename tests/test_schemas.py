"""Unit and property tests for Patchwright Pydantic data contracts."""

from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from patchwright.schemas import (
    ApiVersionPin,
    AuthorizedSpan,
    BlastRadiusHints,
    ChangeSpec,
    CodemodRule,
    ContractCheck,
    EvalHookResult,
    FilePatch,
    PatchPlan,
    PatchRole,
    RuleKind,
    Severity,
    Span,
    StaleMockDiagnosis,
    StructuredEdit,
    ToolResult,
    ToolStatus,
    Vendor,
    VerificationReport,
    compute_call_id,
)


def _sample_rule() -> CodemodRule:
    return CodemodRule(
        rule_id="oa-001",
        kind=RuleKind.RENAME_ATTR_PATH,
        match_symbol="openai.ChatCompletion.create",
        new_symbol="client.chat.completions.create",
    )


def test_strict_forbids_extra_and_is_frozen() -> None:
    rule = _sample_rule()
    with pytest.raises(ValidationError):
        CodemodRule.model_validate({**rule.model_dump(), "unknown": 1})
    with pytest.raises(ValidationError):
        rule.rule_id = "other"  # type: ignore[misc]


def test_mandatory_breaking_requires_rules_or_cross_boundary() -> None:
    with pytest.raises(ValidationError, match="mandatory_breaking"):
        ChangeSpec(
            spec_id="bad-spec",
            vendor=Vendor.STRIPE,
            sdk_package="stripe",
            title="Missing rule and cross_boundary=False",
            severity=Severity.MANDATORY_BREAKING,
            affected_sdk_range="<5.0.0",
            target_sdk_range=">=5.0.0",
        )

    # Cross-boundary without rules is allowed
    cross_spec = ChangeSpec(
        spec_id="cross-spec",
        vendor=Vendor.STRIPE,
        sdk_package="stripe",
        title="Cross-boundary migration",
        severity=Severity.MANDATORY_BREAKING,
        affected_sdk_range=">=2.0.0",
        target_sdk_range=">=2.0.0",
        blast_radius_hints=BlastRadiusHints(cross_boundary=True),
    )
    assert cross_spec.blast_radius_hints.cross_boundary is True

    # Optional feature without rules is allowed
    opt_spec = ChangeSpec(
        spec_id="opt-spec",
        vendor=Vendor.OPENAI,
        sdk_package="openai",
        title="Optional feature",
        severity=Severity.OPTIONAL_FEATURE,
        affected_sdk_range=">=1.0.0",
        target_sdk_range=">=1.0.0",
    )
    assert opt_spec.severity == Severity.OPTIONAL_FEATURE


def test_pep440_specifier_validation() -> None:
    with pytest.raises(ValidationError, match="Invalid PEP 440"):
        ChangeSpec(
            spec_id="bad-range",
            vendor=Vendor.OPENAI,
            sdk_package="openai",
            title="Bad range",
            severity=Severity.OPTIONAL_FEATURE,
            affected_sdk_range="not-a-semver",
            target_sdk_range=">=1.0.0",
        )


def test_api_version_pin_iso_dates_and_invalid_dates() -> None:
    pin = ApiVersionPin(header="Stripe-Version", affected_if=" <2024-06-20 ")
    assert pin.affected_if == "<2024-06-20"

    with pytest.raises(ValidationError):
        ApiVersionPin(header="Stripe-Version", affected_if="2024-06-20")  # missing operator
    with pytest.raises(ValidationError):
        ApiVersionPin(header="Stripe-Version", affected_if="<2024-02-30")  # invalid calendar date


def test_structured_edit_and_authorized_span_validation() -> None:
    valid_sha = "a" * 64
    edit = StructuredEdit(
        file="src/app.py",
        start_line=10,
        end_line=12,
        old_text_sha256=valid_sha,
        new_text="client.chat.completions.create()",
        reason="v0->v1",
        role=PatchRole.CALL_SITE,
    )
    patch = FilePatch(
        file="src/app.py",
        kind="structured_edit",
        edits=[edit],
        role=PatchRole.CALL_SITE,
        tier="B_llm",
    )
    plan = PatchPlan(
        plan_id="plan-1",
        spec_id="openai-v1-chat-completions",
        call_ids=["cid-1"],
        authorized_spans=[
            AuthorizedSpan(
                file="src/app.py",
                start_line=1,
                end_line=25,
                role=PatchRole.CALL_SITE,
                source_reason="call_site_window",
            )
        ],
        patches=[patch],
        token_budget_in=100,
        token_budget_out=50,
    )
    assert len(plan.authorized_spans) == 1

    with pytest.raises(ValidationError):
        StructuredEdit(
            file="src/app.py",
            start_line=10,
            end_line=12,
            old_text_sha256="not-sha256",
            new_text="x",
            reason="y",
            role=PatchRole.CALL_SITE,
        )
    with pytest.raises(ValidationError):
        StructuredEdit(
            file="src/app.py",
            start_line=15,
            end_line=12,
            old_text_sha256=valid_sha,
            new_text="x",
            reason="y",
            role=PatchRole.CALL_SITE,
        )


def test_call_id_distinguishes_columns_on_same_line() -> None:
    c1 = compute_call_id("checkout.py", 17, 4, "stripe.Charge.create")
    c2 = compute_call_id("checkout.py", 17, 32, "stripe.Charge.create")
    assert c1 != c2


def test_verification_report_supports_base_broken_and_draft_only() -> None:
    report = VerificationReport(
        base_sdk_resolved="0.28.1",
        target_sdk_resolved="1.50.0",
        l1_ruff=ToolResult(tool="ruff", status=ToolStatus.PASS, ok=True),
        l1_types=ToolResult(tool="pyright", status=ToolStatus.PASS, ok=True),
        l2_base_tests=ToolResult(tool="pytest", status=ToolStatus.BASE_BROKEN, ok=False),
        l2_patched_tests=ToolResult(tool="pytest", status=ToolStatus.PASS, ok=True),
        l2_stale_mock=StaleMockDiagnosis(classification="NONE"),
        l3_checks=[ContractCheck(call_id="c1", method="sdk_signature", ok=True)],
        nondeterminism_eval=EvalHookResult(status="UNVERIFIED"),
        verdict="PASS_DRAFT_ONLY",
        verdict_reasons=["No .patchwright/evals.yaml present"],
        created_at=datetime.now(UTC),
    )
    assert report.l2_base_tests.status == ToolStatus.BASE_BROKEN
    assert report.verdict == "PASS_DRAFT_ONLY"


@given(
    start=st.integers(min_value=1, max_value=10000),
    end=st.integers(min_value=1, max_value=10000),
)
def test_span_order_property(start: int, end: int) -> None:
    if end < start:
        with pytest.raises(ValidationError):
            Span(file="a.py", start_line=start, start_col=0, end_line=end, end_col=1)
    else:
        s = Span(file="a.py", start_line=start, start_col=0, end_line=end, end_col=1)
        assert s.end_line >= s.start_line
