"""Error handler migrating openai.error.RateLimitError."""

import openai
from openai import OpenAI, RateLimitError

client = OpenAI()


class AppRateLimitError(Exception):
    """Application-level rate-limit error."""


def call_with_retry() -> object:
    try:
        return client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "hi"}],
        )
    except openai.RateLimitError as exc:
        raise AppRateLimitError("rate limited") from exc


def is_rate_limit_error(exc: Exception) -> bool:
    return isinstance(exc, RateLimitError)
