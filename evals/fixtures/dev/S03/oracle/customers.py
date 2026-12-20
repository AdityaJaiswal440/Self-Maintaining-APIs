import os

from stripe import StripeClient

client = StripeClient(api_key=os.environ["STRIPE_API_KEY"])


def onboard_customer(email: str, name: str):
    return client.v1.customers.create(params={"email": email, "name": name})
