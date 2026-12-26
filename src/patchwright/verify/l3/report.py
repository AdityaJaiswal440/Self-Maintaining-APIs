"""The final gate: PASS, PASS_DRAFT_ONLY or FAIL_CLOSED from L1, L2 and L3 (Section 6.5)."""

from __future__ import annotations

from datetime import UTC, datetime

from patchwright.schemas import (
    EvalHookResult,
    StaleMockDiagnosis,
    ToolResult,
    ToolStatus,
    VerificationReport,
)
from patchwright.verify.l2 import L2Result
from patchwright.verify.l3.common import L3Result


def build_verification_report(
    *,
    base_sdk_resolved: str | None,
    target_sdk_resolved: str | None,
    l1_ruff: ToolResult,
    l1_types: ToolResult,
    l2: L2Result | None,
    l3: L3Result | None,
    nondeterminism_eval: EvalHookResult | None = None,
) -> VerificationReport:
    """Apply Section 6.5 final gate rules to compute PASS / PASS_DRAFT_ONLY / FAIL_CLOSED."""
    eval_res = nondeterminism_eval or EvalHookResult(status="NOT_APPLICABLE")
    skipped = ToolResult(tool="pytest", status=ToolStatus.SKIPPED, ok=False, summary="Not run")
    base_tests = l2.base_tests if l2 else skipped
    patched_tests = l2.patched_tests if l2 else skipped
    stale_mock = (
        l2.stale_mock if l2 else StaleMockDiagnosis(classification="NONE", explanation="L2 not run")
    )

    reasons: list[str] = []
    l1_ok = l1_ruff.ok and l1_types.ok
    if not l1_ok:
        reasons.append("L1 static checks failed")

    l2_ok = False
    if l2 is not None:
        if l2.status in ("L2_PASS", "STALE_MOCK_RESOLVED"):
            l2_ok = True
        elif l2.status == "BASE_BROKEN":
            l2_ok = True
            reasons.append("Base tests broken; requiring complete L3 coverage")
        else:
            reasons.append(f"L2 failed with status {l2.status}")
    else:
        reasons.append("L2 did not run")

    l3_ok = (
        l3 is not None
        and not l3.uncovered_call_ids
        and bool(l3.checks)
        and all(c.ok for c in l3.checks)
    )
    if not l3_ok:
        reasons.append(
            f"L3 coverage/validation incomplete (uncovered={l3.uncovered_call_ids if l3 else 'not run'})"
        )

    if l1_ok and l2_ok and l3_ok:
        if eval_res.status in ("NOT_APPLICABLE", "PASSED"):
            verdict = "PASS"
        elif eval_res.status == "UNVERIFIED":
            verdict = "PASS_DRAFT_ONLY"
            reasons.append("Nondeterministic behavior unverified without .patchwright/evals.yaml")
        else:
            verdict = "FAIL_CLOSED"
            reasons.append(f"Eval hook reported {eval_res.status}")
    else:
        verdict = "FAIL_CLOSED"

    return VerificationReport(
        base_sdk_resolved=base_sdk_resolved,
        target_sdk_resolved=target_sdk_resolved,
        l1_ruff=l1_ruff,
        l1_types=l1_types,
        l2_base_tests=base_tests,
        l2_patched_tests=patched_tests,
        l2_stale_mock=stale_mock,
        l3_checks=l3.checks if l3 else [],
        l3_uncovered_call_ids=l3.uncovered_call_ids if l3 else [],
        nondeterminism_eval=eval_res,
        verdict=verdict,
        verdict_reasons=reasons,
        created_at=datetime.now(UTC),
    )
