"""Service calling ChatCompletion through an import alias."""

from openai import OpenAI

client = OpenAI()


class SupportBot:
    def reply(self, text: str) -> object:
        return client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": text}],
        )
