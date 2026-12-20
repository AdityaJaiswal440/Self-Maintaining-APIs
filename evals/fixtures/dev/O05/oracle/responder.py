"""Response subscript access migration."""

from openai import OpenAI

client = OpenAI()


def extract_answer(prompt: str) -> str:
    """Return assistant message content."""
    resp = client.chat.completions.create(
        model="gpt-4",
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.choices[0].message.content
