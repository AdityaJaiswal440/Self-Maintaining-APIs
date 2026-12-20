import os

import stripe

stripe.api_key = os.environ["STRIPE_API_KEY"]


def onboard_customer(email: str, name: str):
    return stripe.Customer.create(email=email, name=name)
