"""Service reusing self.client instantiated via aliased OpenAI."""

from openai import ChatCompletion
from openai import OpenAI as OAI


class SupportBot:
    def __init__(self) -> None:
        self.client = OAI()

    def reply(self, text: str) -> object:
        return ChatCompletion.create(
            model="gpt-4",
            messages=[{"role": "user", "content": text}],
        )
