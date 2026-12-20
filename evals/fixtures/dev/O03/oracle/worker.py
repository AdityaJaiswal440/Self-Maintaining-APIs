"""Single-module global api_key and engine kwarg."""

import os

from openai import OpenAI

client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])


def summarize(text: str) -> object:
    return client.chat.completions.create(
        model="gpt-4",
        messages=[{"role": "user", "content": text}],
    )
