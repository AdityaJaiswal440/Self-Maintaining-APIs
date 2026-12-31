"""Unit tests for LLM secret scrubber, rate limiter, budget tracker, and gateway."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

from patchwright.llm import (
    AirgapViolationError,
    LLMBudgetExhausted,
    LLMBudgetTracker,
    LLMConfig,
    LLMGateway,
    PromptTooLargeError,
    RateLimitError,
    TokenBucket,
    call_with_backoff,
    is_denied_path,
    scrub_text,
    strip_reasoning_channel,
)


class _DummyOut(BaseModel):
    answer: str


def test_canary_secrets_never_leak() -> None:
    canaries = [
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_1234567890abcdefghijklmnopQRSTUV",
        "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        "sk_live_51H7abc1234567890xyz",
        "whsec_1234567890abcdef123456",
        "xoxb-123456789012-1234567890123-abcDEF123456",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
    ]
    payload = "\n".join(f"item_{i} = '{c}'" for i, c in enumerate(canaries))
    res = scrub_text(payload)
    for c in canaries:
        assert c not in res.text
    assert "<REDACTED:" in res.text
    assert len(res.redactions) >= len(canaries)


def test_high_entropy_and_ordinary_identifiers() -> None:
    normal = "def calculate_monthly_invoice_total(stripe_customer_id): return 42"
    res_normal = scrub_text(normal)
    assert res_normal.text == normal

    high_ent = "token_blob = '9xK2mP7qR4sT8vW1zA3bC5dE6fG8hJ0kL'"
    res_high = scrub_text(high_ent)
    assert "9xK2mP7qR4sT8vW1zA3bC5dE6fG8hJ0kL" not in res_high.text
    assert "<REDACTED:" in res_high.text


def test_denied_paths() -> None:
    assert is_denied_path(".env")
    assert is_denied_path("config/.env.production")
    assert is_denied_path("certs/server.pem")
    assert is_denied_path("certs/private.key")
    assert is_denied_path("src/secrets_prod.py")
    assert is_denied_path("credentials.json")
    assert not is_denied_path("src/client.py")


def test_backoff_and_budget_tracker() -> None:
    calls = 0
    sleeps: list[float] = []

    def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RateLimitError("429", retry_after=0.5)
        return "ok"

    assert call_with_backoff(flaky, sleep_fn=sleeps.append) == "ok"
    assert sleeps == [0.5, 0.5]

    def always_limited() -> str:
        raise RateLimitError("RESOURCE_EXHAUSTED")

    with pytest.raises(LLMBudgetExhausted):
        call_with_backoff(always_limited, max_attempts=2, sleep_fn=lambda _: None)

    tracker = LLMBudgetTracker(max_calls=1, max_in_per_call=100, max_usd_per_run=0.30)
    tracker.check_before_call(50)
    tracker.record(in_tokens=50, out_tokens=10, usd=0.0)
    with pytest.raises(LLMBudgetExhausted):
        tracker.check_before_call(10)


def test_token_bucket_bypassed_when_rpm_zero() -> None:
    bucket = TokenBucket(rpm=0, burst=1)
    for _ in range(10):
        bucket.acquire()


def test_airgap_rejects_remote_url() -> None:
    cfg = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        tier="frontier",
        airgap=True,
    )
    with pytest.raises(AirgapViolationError):
        LLMGateway(cfg)


def test_gateway_structured_scrubs_and_logs_hashed_audit(tmp_path: Path) -> None:
    audit_path = tmp_path / "runs" / "r1" / "llm_calls.jsonl"
    cfg = LLMConfig(
        base_url="http://127.0.0.1:8000/v1",
        model="patchwright-local",
        api_key="dummy",
        tier="local",
        rpm=0,
        airgap=True,
    )
    gw = LLMGateway(cfg, audit_log_path=audit_path, keep_snippets=False)

    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = _DummyOut(answer="migrated")

    secret = "sk-proj-secretCanaryValue1234567890"
    with patch("patchwright.llm.gateway.instructor.from_litellm", return_value=fake_client):
        out = gw.structured(
            system="You migrate Python code.",
            user=f"api_key = '{secret}'",
            schema=_DummyOut,
        )

    assert out.answer == "migrated"
    sent_kwargs = fake_client.chat.completions.create.call_args.kwargs
    assert secret not in sent_kwargs["messages"][1]["content"]
    assert "<REDACTED:" in sent_kwargs["messages"][1]["content"]

    entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 1
    assert "user" not in entries[0]
    assert "prompt_sha256" in entries[0]
    assert entries[0]["redactions"] >= 1


def test_prompt_too_large_raises_before_call() -> None:
    cfg = LLMConfig(model="gemini/gemini-2.5-flash", tier="free_cloud", max_in_tokens=50)
    gw = LLMGateway(cfg)
    with pytest.raises(PromptTooLargeError):
        gw.structured(
            system="sys",
            user="word " * 200,
            schema=_DummyOut,
            max_in_tokens=50,
        )


def test_strip_reasoning_channel() -> None:
    raw = '<think>internal reasoning</think>\n{"answer": "ok"}'
    assert strip_reasoning_channel(raw) == '{"answer": "ok"}'
