import requests


def raw_charge(token: str, key: str):
    return requests.post(
        "https://api.stripe.com/v1/charges",
        auth=(key, ""),
        data={"amount": 1500, "currency": "usd", "source": token},
        timeout=10,
    )
