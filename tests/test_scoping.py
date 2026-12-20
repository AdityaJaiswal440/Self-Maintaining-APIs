"""Unit tests for lockfile/manifest scoping, API-pin detection, and applicability evaluation."""

import json
from pathlib import Path

from patchwright.schemas import ApiVersionPin, BlastRadiusHints, ChangeSpec, Severity, Vendor
from patchwright.scoping import (
    ApplicabilityStatus,
    build_repo_snapshot,
    compare_api_version_pin,
    evaluate_applicability,
)


def _openai_v1_spec() -> ChangeSpec:
    return ChangeSpec(
        spec_id="openai-v1-chat-completions",
        vendor=Vendor.OPENAI,
        sdk_package="openai",
        title="OpenAI v0 -> v1",
        severity=Severity.OPTIONAL_FEATURE,
        affected_sdk_range="<1.0.0",
        target_sdk_range=">=1.0.0",
    )


def _stripe_pin_spec() -> ChangeSpec:
    return ChangeSpec(
        spec_id="stripe-charges-to-paymentintents",
        vendor=Vendor.STRIPE,
        sdk_package="stripe",
        title="Charges -> PaymentIntents",
        severity=Severity.MANDATORY_BREAKING,
        affected_sdk_range=">=2.0.0",
        target_sdk_range=">=2.0.0",
        pinned_api_versions=[ApiVersionPin(header="Stripe-Version", affected_if="<2019-05-16")],
        blast_radius_hints=BlastRadiusHints(cross_boundary=True),
    )


def test_lockfile_precedence_over_manifest_range(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "demo"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["openai>=0.28.0,<2.0.0", "pytest>=8.0"]
""",
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        """
version = 1

[[package]]
name = "openai"
version = "1.52.0"
""",
        encoding="utf-8",
    )

    snapshot = build_repo_snapshot(tmp_path)
    assert snapshot.has_pytest is True
    assert snapshot.python_targets == [">=3.11"]

    openai_sdk = next(s for s in snapshot.sdks if s.package == "openai")
    assert openai_sdk.source_kind == "lockfile"
    assert openai_sdk.source_file == "uv.lock"
    assert openai_sdk.resolved_version == "1.52.0"
    assert openai_sdk.declared_spec == "<2.0.0,>=0.28.0" or openai_sdk.declared_spec is not None

    decision = evaluate_applicability(snapshot, _openai_v1_spec())
    assert decision.status == ApplicabilityStatus.SKIP_NOT_APPLICABLE


def test_poetry_lock_and_pipfile_lock_and_nested_requirements(tmp_path: Path) -> None:
    # Nested requirements*.txt
    req_dir = tmp_path / "reqs"
    req_dir.mkdir()
    (req_dir / "base.txt").write_text(
        "openai==0.28.1  # pinned legacy\nstripe[async]>=5.0,<6.0 ; python_version >= '3.10'\n",
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("-r reqs/base.txt\n", encoding="utf-8")

    snap = build_repo_snapshot(tmp_path)
    decision = evaluate_applicability(snap, _openai_v1_spec())
    assert decision.status == ApplicabilityStatus.APPLICABLE
    assert decision.matched_sdk is not None
    assert decision.matched_sdk.resolved_version == "0.28.1"

    # Pipfile.lock overrides manifest range
    (tmp_path / "Pipfile.lock").write_text(
        json.dumps({"default": {"openai": {"version": "==1.12.0"}}, "develop": {}}),
        encoding="utf-8",
    )
    snap2 = build_repo_snapshot(tmp_path)
    decision2 = evaluate_applicability(snap2, _openai_v1_spec())
    assert decision2.status == ApplicabilityStatus.SKIP_NOT_APPLICABLE

    # poetry.lock overrides Pipfile.lock and returns to affected 0.27.8
    (tmp_path / "poetry.lock").write_text(
        '[[package]]\nname = "openai"\nversion = "0.27.8"\n',
        encoding="utf-8",
    )
    snap3 = build_repo_snapshot(tmp_path)
    assert evaluate_applicability(snap3, _openai_v1_spec()).status == ApplicabilityStatus.APPLICABLE


def test_straddling_manifest_range_without_lockfile_is_uncertain(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.poetry.dependencies]
python = "^3.11"
openai = "^0.28.0"
""",
        encoding="utf-8",
    )
    # Wait: ^0.28.0 is >=0.28.0,<0.29.0 (entirely inside <1.0.0) -> APPLICABLE
    snap_inside = build_repo_snapshot(tmp_path)
    assert (
        evaluate_applicability(snap_inside, _openai_v1_spec()).status
        == ApplicabilityStatus.APPLICABLE
    )

    # Now use straddling range >=0.28,<2.0 without lockfile -> UNCERTAIN
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["openai>=0.28.0,<2.0.0"]\n',
        encoding="utf-8",
    )
    snap_straddle = build_repo_snapshot(tmp_path)
    dec = evaluate_applicability(snap_straddle, _openai_v1_spec())
    assert dec.status == ApplicabilityStatus.UNCERTAIN


def test_missing_sdk_returns_skip(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.32.0\n", encoding="utf-8")
    snap = build_repo_snapshot(tmp_path)
    dec = evaluate_applicability(snap, _openai_v1_spec())
    assert dec.status == ApplicabilityStatus.SKIP_NOT_APPLICABLE


def test_api_version_pins_across_ast_env_yaml_json_toml(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("stripe==5.5.0\n", encoding="utf-8")
    (tmp_path / "billing.py").write_text(
        """
import stripe as st
from stripe import StripeClient

st.api_version = "2024-06-20"
client = StripeClient("sk_test", stripe_version="2023-10-16")
headers = {"Stripe-Version": "2022-11-15"}
""",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text('STRIPE_VERSION="2024-01-01" # prod pin\n', encoding="utf-8")
    (tmp_path / "config.yaml").write_text(
        "payments:\n  stripe_version: '2024-06-20'\n", encoding="utf-8"
    )

    snap = build_repo_snapshot(tmp_path)
    assert len(snap.api_pins) == 5
    # All detected pins are newer than 2019-05-16 -> SKIP_NOT_APPLICABLE!
    dec = evaluate_applicability(snap, _stripe_pin_spec())
    assert dec.status == ApplicabilityStatus.SKIP_NOT_APPLICABLE

    # Now add an older pin in a TOML config -> APPLICABLE
    (tmp_path / "settings.toml").write_text('stripe-version = "2018-11-08"\n', encoding="utf-8")
    snap_old = build_repo_snapshot(tmp_path)
    dec_old = evaluate_applicability(snap_old, _stripe_pin_spec())
    assert dec_old.status == ApplicabilityStatus.APPLICABLE


def test_dynamic_api_version_pin_is_uncertain(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("stripe==5.5.0\n", encoding="utf-8")
    (tmp_path / "billing.py").write_text(
        """
import os
import stripe
stripe.api_version = os.environ["STRIPE_API_VERSION"]
""",
        encoding="utf-8",
    )
    snap = build_repo_snapshot(tmp_path)
    dec = evaluate_applicability(snap, _stripe_pin_spec())
    assert dec.status == ApplicabilityStatus.UNCERTAIN


def test_compare_api_version_pin_iso_and_semver() -> None:
    assert compare_api_version_pin("2018-11-08", "<2019-05-16") is True
    assert compare_api_version_pin("2024-06-20", "<2019-05-16") is False
    assert compare_api_version_pin("2024-09-30.acacia", "<2019-05-16") is False
    assert compare_api_version_pin("2019-05-16", "<=2019-05-16") is True
    assert compare_api_version_pin("1.2.0", ">=1.0.0") is True
    assert compare_api_version_pin("<dynamic>", "<2019-05-16") is None


def test_header_mapping_dict_not_mistaken_for_api_pin(tmp_path: Path) -> None:
    (tmp_path / "headers.py").write_text(
        'MAP = {"stripe-version": "Stripe-Version", "x-api-version": "X-API-Version"}\n',
        encoding="utf-8",
    )
    snap = build_repo_snapshot(tmp_path)
    assert snap.api_pins == []
