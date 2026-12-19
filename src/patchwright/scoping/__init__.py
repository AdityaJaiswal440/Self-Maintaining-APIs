"""Version and API-pin scoping exports."""

from patchwright.scoping.evaluator import (
    ApplicabilityStatus,
    ScopingDecision,
    build_repo_snapshot,
    evaluate_applicability,
)
from patchwright.scoping.pins import collect_api_pins, compare_api_version_pin
from patchwright.scoping.versions import collect_sdk_dependencies, iter_repo_files

__all__ = [
    "ApplicabilityStatus",
    "ScopingDecision",
    "build_repo_snapshot",
    "collect_api_pins",
    "collect_sdk_dependencies",
    "compare_api_version_pin",
    "evaluate_applicability",
    "iter_repo_files",
]
