"""Service calling ChatCompletion through an import alias."""

from openai import ChatCompletion as Chat


class SupportBot:
    def reply(self, text: str) -> object:
        return Chat.create(
            model="gpt-4",
            messages=[{"role": "user", "content": text}],
        )
