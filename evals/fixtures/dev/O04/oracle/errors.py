"""Error handler migrating openai.error.RateLimitError."""

import openai
from openai import OpenAI, RateLimitError

client = OpenAI()


def call_with_retry() -> object:
    try:
        return client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "hi"}],
        )
    except openai.RateLimitError as exc:
        raise RateLimitError("rate limited") from exc
