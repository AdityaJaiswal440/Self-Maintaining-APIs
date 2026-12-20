import stripe


def create_taxed_invoice(customer_id: str):
    return stripe.Invoice.create(
        customer=customer_id,
        billing="charge_automatically",
        tax_percent=8.25,
    )
