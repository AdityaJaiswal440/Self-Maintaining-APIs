from openai import OpenAI

client = OpenAI()


def generate(prompt: str):
    params = {"model": "gpt-4o", "max_tokens": 256}
    return client.chat.completions.create(
        messages=[{"role": "user", "content": prompt}],
        **params,
    )
