import stripe


def charge_card(customer_id: str, token_id: str):
    return stripe.PaymentIntent.create(
        amount=500,
        currency="usd",
        customer=customer_id,
        payment_method=token_id,
    )
