"""Response subscript access migration."""

import openai


def extract_answer(prompt: str) -> str:
    """Return assistant message content."""
    resp = openai.ChatCompletion.create(
        model="gpt-4",
        messages=[{"role": "user", "content": prompt}],
    )
    return resp["choices"][0]["message"]["content"]
