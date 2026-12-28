from openai import OpenAI

client = OpenAI()


def summarize(text: str) -> str | None:
    response = client.chat.completions.create(
        model="gpt-4-0613",
        messages=[{"role": "user", "content": f"Summarize in one sentence: {text}"}],
    )
    return response.choices[0].message.content
