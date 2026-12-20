"""Customer chat helper using openai v0."""

from openai import OpenAI

client = OpenAI()


def ask(prompt: str) -> object:
    """Send a chat completion request."""
    return client.chat.completions.create(
        model="gpt-4",
        messages=[{"role": "user", "content": prompt}],
    )
