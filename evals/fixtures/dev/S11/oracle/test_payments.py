from unittest.mock import patch

import payments


def test_charge_card_sends_the_token():
    with patch("stripe.PaymentIntent.create", return_value={"id": "pi_1"}) as mock_create:
        assert payments.charge_card("cus_1", "pm_card_visa")["id"] == "pi_1"
    assert mock_create.call_args.kwargs["payment_method"] == "pm_card_visa"
