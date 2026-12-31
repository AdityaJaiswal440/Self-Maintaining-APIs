"""Hybrid LLM gateway, secret scrubber, and rate-limiter package."""

from patchwright.llm.gateway import (
    AirgapViolationError,
    CapabilityProbeError,
    LLMConfig,
    LLMGateway,
    PromptTooLargeError,
    count_tokens,
    strip_reasoning_channel,
)
from patchwright.llm.ratelimit import (
    LLMBudgetExhausted,
    LLMBudgetTracker,
    RateLimitError,
    TokenBucket,
    call_with_backoff,
)
from patchwright.llm.scrub import ScrubResult, is_denied_path, scrub_text, shannon_entropy

__all__ = [
    "AirgapViolationError",
    "CapabilityProbeError",
    "LLMBudgetExhausted",
    "LLMBudgetTracker",
    "LLMConfig",
    "LLMGateway",
    "PromptTooLargeError",
    "RateLimitError",
    "ScrubResult",
    "TokenBucket",
    "call_with_backoff",
    "count_tokens",
    "is_denied_path",
    "scrub_text",
    "shannon_entropy",
    "strip_reasoning_channel",
]
