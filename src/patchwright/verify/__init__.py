"""Verification layer: Phase A env prep, L1 static checks, L2 runtime tests, and orchestration."""

from patchwright.verify import env_prep, l1_static, verification_orchestration
from patchwright.verify.env_prep import Environments, EnvPrepError, prepare_environments
from patchwright.verify.l1_static import Finding, L1Result, ToolError, run_l1
from patchwright.verify.l2 import L2Result, run_l2
from patchwright.verify.l3_contract import L3Result, build_verification_report, run_l3
from patchwright.verify.verification_orchestration import VerificationResult

__all__ = [
    "EnvPrepError",
    "Environments",
    "Finding",
    "L1Result",
    "L2Result",
    "L3Result",
    "ToolError",
    "VerificationResult",
    "build_verification_report",
    "env_prep",
    "l1_static",
    "prepare_environments",
    "run_l1",
    "run_l2",
    "run_l3",
    "verification_orchestration",
]
