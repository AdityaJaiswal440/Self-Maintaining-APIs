from unittest.mock import patch

import invoicing


def test_create_taxed_invoice():
    with patch("stripe.Invoice.create", return_value={"id": "in_1"}):
        res = invoicing.create_taxed_invoice("cus_1")
        assert res["id"] == "in_1"
