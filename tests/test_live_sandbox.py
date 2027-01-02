"""Tests for Phase 5A.1 opt-in live sandbox probes (Stripe test-mode & OpenAI 1-token dry-run)."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.registry.loader import load_specs_from_registry
from patchwright.verify.l3.live_sandbox import (
    build_live_sandbox_runner,
    validate_stripe_test_key,
)


def test_validate_stripe_test_key_rejects_live_keys() -> None:
    validate_stripe_test_key("sk_test_12345")
    validate_stripe_test_key("rk_test_67890")
    with pytest.raises(ValueError, match="Refusing non-test Stripe key"):
        validate_stripe_test_key("sk_live_danger")
    with pytest.raises(ValueError, match="Refusing non-test Stripe key"):
        validate_stripe_test_key("rk_live_danger")


def test_live_sandbox_runner_stripe_and_openai_probes(tmp_path: Path) -> None:
    seen: list[tuple[Path, str, dict[str, str]]] = []

    def fake_exec(venv: Path, script: str, env_vars: dict[str, str]) -> tuple[int, str]:
        seen.append((venv, script, env_vars))
        return 0, "ok"

    runner = build_live_sandbox_runner(
        stripe_test_key="sk_test_abc",
        openai_dry_run_key="sk-proj-test",
        target_venv=tmp_path / "venv",
        container_exec_fn=fake_exec,
    )
    assert runner is not None

    stripe_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-client-migration"]
    )[0]
    openai_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-model-retire-gpt-4-0613"]
    )[0]

    s_checks = runner(stripe_spec, tmp_path)
    assert len(s_checks) == 1 and s_checks[0].ok
    assert seen[0][2] == {"STRIPE_TEST_KEY": "sk_test_abc"}

    o_checks = runner(openai_spec, tmp_path)
    assert len(o_checks) == 1 and o_checks[0].ok
    assert seen[1][2]["OPENAI_DRY_RUN_KEY"] == "sk-proj-test"
    assert "PATCHWRIGHT_TARGET_MODEL" in seen[1][2]
