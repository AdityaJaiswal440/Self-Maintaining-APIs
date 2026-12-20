import stripe as st


def create_draft(customer_id: str):
    return st.Invoice.create(customer=customer_id, collection_method="send_invoice")
