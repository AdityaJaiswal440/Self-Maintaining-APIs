from unittest.mock import patch

import payments
import stripe


def test_charge_card():
    with patch("stripe.PaymentIntent.create", return_value={"id": "pi_1"}) as mock_pi:
        payments.charge_card("cus_1", "pm_card_visa")
        mock_pi.assert_called_with(
            amount=500, currency="usd", customer="cus_1", payment_method="pm_card_visa"
        )


def test_direct_call_is_mocked():
    with patch("stripe.PaymentIntent.create", return_value={"id": "pi_2"}):
        assert stripe.PaymentIntent.create(amount=1, currency="usd", payment_method="tok")["id"] == "pi_2"
