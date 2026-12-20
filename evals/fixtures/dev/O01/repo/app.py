"""Customer chat helper using openai v0."""

import openai


def ask(prompt: str) -> object:
    """Send a chat completion request."""
    return openai.ChatCompletion.create(
        model="gpt-4",
        messages=[{"role": "user", "content": prompt}],
    )
