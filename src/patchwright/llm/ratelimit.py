"""Token-bucket rate limiting, jittered backoff, and per-run LLM budgets (Section 6.6)."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")


class LLMBudgetExhausted(RuntimeError):
    """Raised when per-run call/token/USD budget or retry budget is exhausted."""


class RateLimitError(Exception):
    """Normalized rate-limit exception carrying optional Retry-After seconds."""

    def __init__(self, message: str = "rate limited", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TokenBucket:
    """Thread-safe RPM token bucket. `rpm <= 0` disables throttling (for local serving)."""

    def __init__(self, rpm: int = 5, burst: int = 1) -> None:
        self.rpm = rpm
        self.capacity = max(1.0, float(burst))
        self.tokens = self.capacity
        self.refill_rate = rpm / 60.0 if rpm > 0 else 0.0
        self.last_refill = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        if self.rpm <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.last_refill)
                self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_rate)
                self.last_refill = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait_sec = (1.0 - self.tokens) / self.refill_rate
            time.sleep(max(0.01, wait_sec))


def _extract_retry_after(exc: BaseException) -> float | None:
    if isinstance(exc, RateLimitError):
        return exc.retry_after
    resp = getattr(exc, "response", None)
    if resp is not None:
        headers = getattr(resp, "headers", None)
        if headers and "retry-after" in headers:
            try:
                return float(headers["retry-after"])
            except (TypeError, ValueError):
                return None
    return None


def _is_rate_limit_exception(exc: BaseException) -> bool:
    if isinstance(exc, RateLimitError):
        return True
    name = type(exc).__name__.lower()
    if "ratelimit" in name:
        return True
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    msg = str(exc).lower()
    return "429" in msg or "resource_exhausted" in msg or "rate limit" in msg


def call_with_backoff(
    fn: Callable[[], T],
    *,
    base: float = 2.0,
    cap: float = 60.0,
    max_attempts: int = 6,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute `fn` with full-jitter exponential backoff on 429 / RESOURCE_EXHAUSTED."""
    for attempt in range(max_attempts):
        try:
            return fn()
        except BaseException as exc:
            if not _is_rate_limit_exception(exc):
                raise
            if attempt + 1 >= max_attempts:
                raise LLMBudgetExhausted(
                    f"LLM rate limit persisted after {max_attempts} attempts: {exc}"
                ) from exc
            retry_after = _extract_retry_after(exc)
            sleep = (
                retry_after
                if retry_after is not None and retry_after > 0
                else random.uniform(0.0, min(cap, base * (2**attempt)))
            )
            sleep_fn(sleep)
    raise LLMBudgetExhausted(f"LLM rate limit persisted after {max_attempts} attempts")


@dataclass
class LLMBudgetTracker:
    """Tracks per-run calls, input/output tokens, and USD spend."""

    max_calls: int = 30
    max_in_per_call: int = 24_000
    max_usd_per_run: float = 0.30
    calls_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    usd_spent: float = 0.0

    def check_before_call(self, est_in_tokens: int) -> None:
        if self.calls_used >= self.max_calls:
            raise LLMBudgetExhausted(
                f"LLM call budget exhausted ({self.calls_used}/{self.max_calls} calls)"
            )
        if est_in_tokens > self.max_in_per_call:
            raise LLMBudgetExhausted(
                f"Prompt size {est_in_tokens} exceeds per-call cap {self.max_in_per_call}"
            )
        if self.max_usd_per_run > 0 and self.usd_spent >= self.max_usd_per_run:
            raise LLMBudgetExhausted(
                f"LLM USD budget exhausted (${self.usd_spent:.4f} >= ${self.max_usd_per_run:.4f})"
            )

    def record(self, *, in_tokens: int, out_tokens: int, usd: float = 0.0) -> None:
        self.calls_used += 1
        self.tokens_in += max(0, in_tokens)
        self.tokens_out += max(0, out_tokens)
        self.usd_spent += max(0.0, usd)
        if self.max_usd_per_run > 0 and self.usd_spent > self.max_usd_per_run:
            raise LLMBudgetExhausted(
                f"LLM USD budget exceeded (${self.usd_spent:.4f} > ${self.max_usd_per_run:.4f})"
            )
