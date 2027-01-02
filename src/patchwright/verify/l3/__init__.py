"""L3: contract verification of a patched repo (ARCHITECTURE.md 6.5).

`contract.run_l3` runs everything. `calls` matches planned calls, `repo_checks` looks beyond the
plan, `payload` and `recordings` check request bodies, and `report` holds the final gate.
"""

from patchwright.verify.l3.common import L3Result
from patchwright.verify.l3.contract import run_l3
from patchwright.verify.l3.live_sandbox import build_live_sandbox_runner, validate_stripe_test_key
from patchwright.verify.l3.recordings import RecorderError, run_recorded_http_in_sandbox
from patchwright.verify.l3.repo_checks import leftover_checks
from patchwright.verify.l3.report import build_verification_report

__all__ = [
    "L3Result",
    "RecorderError",
    "build_live_sandbox_runner",
    "build_verification_report",
    "leftover_checks",
    "run_l3",
    "run_recorded_http_in_sandbox",
    "validate_stripe_test_key",
]
