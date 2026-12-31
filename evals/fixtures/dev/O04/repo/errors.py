"""Error handler migrating openai.error.RateLimitError."""

import openai
from openai.error import RateLimitError


class AppRateLimitError(Exception):
    """Application-level rate-limit error."""


def call_with_retry() -> object:
    try:
        return openai.ChatCompletion.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "hi"}],
        )
    except openai.error.RateLimitError as exc:
        raise AppRateLimitError("rate limited") from exc


def is_rate_limit_error(exc: Exception) -> bool:
    return isinstance(exc, RateLimitError)
