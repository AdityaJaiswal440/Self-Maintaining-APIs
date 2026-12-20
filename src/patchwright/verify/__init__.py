"""Verification layer: Phase A env prep, L1 static checks, L2 runtime tests, and orchestration."""

from patchwright.verify import env_prep, l1_static, verification_orchestration
from patchwright.verify.env_prep import Environments, EnvPrepError, prepare_environments
from patchwright.verify.l1_static import Finding, L1Result, ToolError, run_l1
from patchwright.verify.l2 import L2Result, run_l2
from patchwright.verify.verification_orchestration import VerificationResult

__all__ = [
    "EnvPrepError",
    "Environments",
    "Finding",
    "L1Result",
    "L2Result",
    "ToolError",
    "VerificationResult",
    "env_prep",
    "l1_static",
    "prepare_environments",
    "run_l1",
    "run_l2",
    "verification_orchestration",
]
