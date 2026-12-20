import os

import openai

openai.api_key = os.environ.get("OPENAI_API_KEY", "sk-test")


def reply(prompt: str):
    return openai.ChatCompletion.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
    )
