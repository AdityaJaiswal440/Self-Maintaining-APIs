import stripe


class BillingGateway:
    def process_payment(self, amount: int, currency: str, **payload):
        return stripe.PaymentIntent.create(amount=amount, currency=currency, **payload)


def charge_user(gateway: BillingGateway, pm_token: str):
    extras = {"payment_method": pm_token}
    return gateway.process_payment(1200, "usd", **extras)
