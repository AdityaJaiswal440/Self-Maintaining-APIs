import stripe


def issue_invoice(customer_id: str):
    """Create a Stripe invoice cleanly."""
    return stripe.Invoice.create(
        customer=customer_id,
        collection_method="charge_automatically",
    )
