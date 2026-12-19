"""Repository dependency snapshot builder and ChangeSpec applicability evaluator."""

from __future__ import annotations

import subprocess
from enum import Enum
from pathlib import Path

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from pydantic import Field

from patchwright.schemas import (
    ChangeSpec,
    DetectedApiPin,
    DetectedSdk,
    RepoDependencySnapshot,
    Strict,
)
from patchwright.scoping.pins import collect_api_pins, compare_api_version_pin
from patchwright.scoping.versions import collect_sdk_dependencies, specifiers_straddle


class ApplicabilityStatus(str, Enum):
    APPLICABLE = "APPLICABLE"
    SKIP_NOT_APPLICABLE = "SKIP_NOT_APPLICABLE"
    UNCERTAIN = "UNCERTAIN"


class ScopingDecision(Strict):
    """Result of evaluating a ChangeSpec against a repository's dependencies and API pins."""

    spec_id: str
    status: ApplicabilityStatus
    reason: str
    matched_sdk: DetectedSdk | None = None
    matched_pins: list[DetectedApiPin] = Field(default_factory=list)


def _resolve_repo_sha(repo_root: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return "0" * 40


def build_repo_snapshot(repo_root: Path, *, repo_sha: str | None = None) -> RepoDependencySnapshot:
    """Inspect dependencies, API pins, and pytest availability without mutating repo_root."""
    root = repo_root.resolve()
    sdks, python_targets, has_pytest = collect_sdk_dependencies(root)
    api_pins = collect_api_pins(root)
    sha = repo_sha or _resolve_repo_sha(root)
    return RepoDependencySnapshot(
        repo_sha=sha,
        python_targets=python_targets,
        sdks=sdks,
        api_pins=api_pins,
        has_pytest=has_pytest,
        test_command="pytest" if has_pytest else None,
    )


def evaluate_applicability(
    snapshot: RepoDependencySnapshot,
    spec: ChangeSpec,
) -> ScopingDecision:
    """Evaluate whether spec applies to snapshot based on SDK semver and API-version pins."""
    target_pkg = canonicalize_name(spec.sdk_package)
    matched_sdk = next((s for s in snapshot.sdks if s.package == target_pkg), None)

    if matched_sdk is None:
        return ScopingDecision(
            spec_id=spec.spec_id,
            status=ApplicabilityStatus.SKIP_NOT_APPLICABLE,
            reason=f"SDK {spec.sdk_package!r} not found in lockfiles or manifests",
        )

    affected_set = SpecifierSet(spec.affected_sdk_range)
    sdk_status = ApplicabilityStatus.APPLICABLE
    sdk_reason = ""

    if matched_sdk.resolved_version is not None:
        try:
            is_in_range = affected_set.contains(matched_sdk.resolved_version, prereleases=True)
        except InvalidSpecifier:
            is_in_range = False
        if not is_in_range:
            return ScopingDecision(
                spec_id=spec.spec_id,
                status=ApplicabilityStatus.SKIP_NOT_APPLICABLE,
                reason=(
                    f"Resolved {target_pkg}=={matched_sdk.resolved_version} "
                    f"({matched_sdk.source_file}) is outside {spec.affected_sdk_range}"
                ),
                matched_sdk=matched_sdk,
            )
        sdk_reason = (
            f"Resolved {target_pkg}=={matched_sdk.resolved_version} "
            f"matches {spec.affected_sdk_range}"
        )
    elif matched_sdk.declared_spec is not None:
        can_aff, can_unaff = specifiers_straddle(
            matched_sdk.declared_spec, spec.affected_sdk_range
        )
        if not can_aff:
            return ScopingDecision(
                spec_id=spec.spec_id,
                status=ApplicabilityStatus.SKIP_NOT_APPLICABLE,
                reason=(
                    f"Declared range {target_pkg}{matched_sdk.declared_spec} "
                    f"is completely outside {spec.affected_sdk_range}"
                ),
                matched_sdk=matched_sdk,
            )
        if can_aff and can_unaff:
            sdk_status = ApplicabilityStatus.UNCERTAIN
            sdk_reason = (
                f"Declared range {target_pkg}{matched_sdk.declared_spec} "
                f"straddles affected range {spec.affected_sdk_range} without lockfile"
            )
        else:
            sdk_reason = (
                f"Declared range {target_pkg}{matched_sdk.declared_spec} "
                f"lies inside {spec.affected_sdk_range}"
            )
    else:
        sdk_status = ApplicabilityStatus.UNCERTAIN
        sdk_reason = f"Dependency {target_pkg} declared with no version specifier or lockfile"

    # Check pinned API versions (e.g., Stripe-Version) when the spec constrains them
    matching_pins: list[DetectedApiPin] = []
    if spec.pinned_api_versions:
        pin_verdicts: list[bool | None] = []
        for spec_pin in spec.pinned_api_versions:
            for repo_pin in snapshot.api_pins:
                if repo_pin.header.lower() == spec_pin.header.lower():
                    matching_pins.append(repo_pin)
                    pin_verdicts.append(
                        compare_api_version_pin(repo_pin.value, spec_pin.affected_if)
                    )

        if matching_pins:
            if any(v is None for v in pin_verdicts):
                return ScopingDecision(
                    spec_id=spec.spec_id,
                    status=ApplicabilityStatus.UNCERTAIN,
                    reason="Detected dynamic or unparseable API version pin",
                    matched_sdk=matched_sdk,
                    matched_pins=matching_pins,
                )
            if not any(v is True for v in pin_verdicts):
                vals = ", ".join(f"{p.header}={p.value}" for p in matching_pins)
                return ScopingDecision(
                    spec_id=spec.spec_id,
                    status=ApplicabilityStatus.SKIP_NOT_APPLICABLE,
                    reason=f"Pinned API version(s) outside affected range: {vals}",
                    matched_sdk=matched_sdk,
                    matched_pins=matching_pins,
                )
            pin_vals = ", ".join(f"{p.header}={p.value}" for p in matching_pins)
            return ScopingDecision(
                spec_id=spec.spec_id,
                status=sdk_status,
                reason=f"{sdk_reason}; pinned API version matches ({pin_vals})",
                matched_sdk=matched_sdk,
                matched_pins=matching_pins,
            )

    return ScopingDecision(
        spec_id=spec.spec_id,
        status=sdk_status,
        reason=sdk_reason,
        matched_sdk=matched_sdk,
    )
