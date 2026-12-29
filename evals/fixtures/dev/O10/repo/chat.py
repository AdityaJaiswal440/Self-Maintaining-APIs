import os
from pathlib import Path

import yaml
from openai import OpenAI

SETTINGS = yaml.safe_load(Path(__file__).with_name("settings.yaml").read_text())
MODEL = os.environ.get("OPENAI_MODEL") or SETTINGS["model"]

client = OpenAI()


def ask(question: str) -> str | None:
    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": question}],
    )
    return response.choices[0].message.content
