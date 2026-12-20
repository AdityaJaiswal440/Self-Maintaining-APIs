from unittest.mock import patch

import payments


def test_charge_card():
    with patch("stripe.PaymentIntent.create", return_value={"id": "pi_1"}) as mock_pi:
        res = payments.charge_card("cus_1", "pm_card_visa")
        assert res["id"] == "pi_1"
        mock_pi.assert_called_with(
            amount=500,
            currency="usd",
            customer="cus_1",
            payment_method="pm_card_visa",
        )
