import stripe


def create_charge(amount_cents: int, token: str):
    return stripe.Charge.create(amount=amount_cents, currency="usd", source=token)


def stripe_webhook(payload: bytes, sig_header: str):
    event = stripe.Webhook.construct_event(payload, sig_header, "whsec_demo")
    if event["type"] == "charge.succeeded":
        return {"status": "paid"}
    return {"status": "ignored"}
