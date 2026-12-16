"""Smoke tests for the Self-Maintaining APIs project scaffold."""

from backend.app import health
from backend.pipeline.models import ChangeRecord


def test_health_endpoint() -> None:
    assert health() == {"status": "ok"}


def test_change_record_model() -> None:
    record = ChangeRecord(
        change_id="sample-change",
        date="2026-01-01",
        change_type="breaking",
        sdk_method="stripe.PaymentIntent.confirm",
        old_pattern="source=...",
        new_pattern="payment_method=...",
        migration_note="Replace source with payment_method.",
        severity="high",
    )
    assert record.requires_action is True
