"""Single-module global api_key and engine kwarg."""

import os

import openai

openai.api_key = os.environ["OPENAI_API_KEY"]


def summarize(text: str) -> object:
    return openai.ChatCompletion.create(
        engine="gpt-4",
        messages=[{"role": "user", "content": text}],
    )
