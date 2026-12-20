"""Error handler migrating openai.error.RateLimitError."""

import openai
from openai.error import RateLimitError


def call_with_retry() -> object:
    try:
        return openai.ChatCompletion.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "hi"}],
        )
    except openai.error.RateLimitError as exc:
        raise RateLimitError("rate limited") from exc
