"""Opt-in isolated live sandbox probes for Stripe test mode and OpenAI 1-token dry runs."""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path

from patchwright.schemas import ChangeSpec, ContractCheck, RuleKind, Vendor
from patchwright.verify.docker_sandbox import SandboxError, find_image, read_only_mount
from patchwright.verify.l3.common import make_check

_STRIPE_LIVE_PREFIXES = ("sk_live_", "rk_live_")
_STRIPE_TEST_PREFIXES = ("sk_test_", "rk_test_")

_STRIPE_PROBE_SCRIPT = """
import os
from stripe import StripeClient

client = StripeClient(api_key=os.environ["STRIPE_TEST_KEY"])
cust = client.v1.customers.create(params={"description": "patchwright-live-sandbox"})
try:
    client.v1.customers.retrieve(cust.id)
finally:
    client.v1.customers.delete(cust.id)
"""

_OPENAI_PROBE_SCRIPT = """
import os
from openai import OpenAI

client = OpenAI(api_key=os.environ["OPENAI_DRY_RUN_KEY"])
client.chat.completions.create(
    model=os.environ["PATCHWRIGHT_TARGET_MODEL"],
    messages=[{"role": "user", "content": "ping"}],
    max_completion_tokens=1,
)
"""


def _target_openai_model(spec: ChangeSpec) -> str:
    for rule in spec.deterministic_codemod_rule:
        if rule.kind == RuleKind.REPLACE_LITERAL and rule.kwarg_map:
            return next(iter(rule.kwarg_map.values()))
    return "gpt-4o-mini"


def _run_in_isolated_network_container(
    *,
    venv: Path,
    script: str,
    env_vars: dict[str, str],
) -> tuple[int, str]:
    image = find_image()
    container = f"patchwright-live-{uuid.uuid4().hex}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--name",
        container,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,size=128m",
        "--cpus",
        "1",
        "--memory",
        "512m",
        "--pids-limit",
        "64",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "10001:10001",
        *read_only_mount(venv, "/venv"),
    ]
    for k, v in env_vars.items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [image.image_id, "timeout", "30", "/venv/bin/python", "-c", script]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=45)
    return proc.returncode, (proc.stderr or proc.stdout).strip()


def validate_stripe_test_key(key: str) -> None:
    """Refuse live Stripe keys fail-closed; accept only sk_test_ / rk_test_."""
    cleaned = key.strip()
    if cleaned.startswith(_STRIPE_LIVE_PREFIXES) or not cleaned.startswith(_STRIPE_TEST_PREFIXES):
        raise ValueError("Refusing non-test Stripe key; expected sk_test_... or rk_test_...")


def build_live_sandbox_runner(
    *,
    stripe_test_key: str | None = None,
    openai_dry_run_key: str | None = None,
    target_venv: Path | None = None,
    container_exec_fn: Callable[[Path, str, dict[str, str]], tuple[int, str]] | None = None,
) -> Callable[[ChangeSpec, Path], list[ContractCheck]] | None:
    """
    Build an optional L3 sandbox_live_runner for --stripe-test-key / --openai-dry-run.

    Returns None when neither key is supplied (off by default).
    """
    if not stripe_test_key and not openai_dry_run_key:
        return None
    if stripe_test_key:
        validate_stripe_test_key(stripe_test_key)

    def _exec(venv: Path, script: str, env_vars: dict[str, str]) -> tuple[int, str]:
        if container_exec_fn is not None:
            return container_exec_fn(venv, script, env_vars)
        return _run_in_isolated_network_container(venv=venv, script=script, env_vars=env_vars)

    def _runner(spec: ChangeSpec, _patched_repo: Path) -> list[ContractCheck]:
        if target_venv is None:
            return [
                make_check(
                    "live_sandbox:env",
                    "Live sandbox requested without target_venv path",
                    method="sandbox_live",
                    ok=False,
                )
            ]

        if spec.vendor == Vendor.STRIPE and stripe_test_key:
            try:
                code, output = _exec(
                    target_venv,
                    _STRIPE_PROBE_SCRIPT,
                    {"STRIPE_TEST_KEY": stripe_test_key.strip()},
                )
            except (SandboxError, OSError, subprocess.TimeoutExpired) as exc:
                return [
                    make_check(
                        "live_sandbox:stripe",
                        f"Stripe test-mode probe failed to launch: {exc}",
                        method="sandbox_live",
                        ok=False,
                    )
                ]
            return [
                make_check(
                    "live_sandbox:stripe",
                    "Stripe test-mode create/retrieve/delete succeeded"
                    if code == 0
                    else f"Stripe test-mode probe failed ({code}): {output[:300]}",
                    method="sandbox_live",
                    ok=(code == 0),
                )
            ]

        if spec.vendor == Vendor.OPENAI and openai_dry_run_key:
            model = _target_openai_model(spec)
            try:
                code, output = _exec(
                    target_venv,
                    _OPENAI_PROBE_SCRIPT,
                    {
                        "OPENAI_DRY_RUN_KEY": openai_dry_run_key.strip(),
                        "PATCHWRIGHT_TARGET_MODEL": model,
                    },
                )
            except (SandboxError, OSError, subprocess.TimeoutExpired) as exc:
                return [
                    make_check(
                        "live_sandbox:openai",
                        f"OpenAI 1-token dry-run failed to launch: {exc}",
                        method="sandbox_live",
                        ok=False,
                    )
                ]
            return [
                make_check(
                    "live_sandbox:openai",
                    f"OpenAI 1-token dry-run passed on {model}"
                    if code == 0
                    else f"OpenAI 1-token dry-run failed ({code}): {output[:300]}",
                    method="sandbox_live",
                    ok=(code == 0),
                )
            ]

        return []

    return _runner
