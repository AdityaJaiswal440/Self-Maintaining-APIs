import stripe


def bill_customer(token: str):
    return stripe.Charge.create(amount=2500, currency="usd", source=token)
