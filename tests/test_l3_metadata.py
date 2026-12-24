"""Stripe sends metadata as text, so a plain number there is fine. Nothing else gets looser."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.verify import l3_contract
from patchwright.verify.l3_contract import run_l3
from tests.test_l3_hardening import (
    load_spec,
    migrated_repo,
    stripe_py,  # noqa: F401 - fixture
)

PAYMENT = "stripe-paymentintent-source-rename"


def static_check(sdk: str = "stripe", schema: dict | None = None, **payload: object):
    spec = load_spec(PAYMENT)
    assert spec.contract_schema_delta is not None
    changes: dict = {"sdk_package": sdk, "vendor": sdk}
    if schema is not None:
        body = dict(spec.contract_schema_delta.request_body_schema or {})
        body["properties"] = {**body["properties"], **schema}
        delta = spec.contract_schema_delta.model_copy(update={"request_body_schema": body})
        changes["contract_schema_delta"] = delta
    values = {"amount": 500, "currency": "usd", **payload}
    return l3_contract._validate_payload_against_schema(
        "c", {k: (v, True) for k, v in values.items()}, spec.model_copy(update=changes)
    )


@pytest.mark.parametrize("value", [17, 0, -3, 1.5, "17"])
def test_a_plain_number_in_metadata_passes(value: object) -> None:
    assert static_check(metadata={"order": value}).ok


@pytest.mark.parametrize(
    "metadata",
    [
        {"order": [1]},
        {"order": {"id": 1}},
        {"order": None},
        {"order": True},
        {"order": float("inf")},
        {"ok": 1, "order": [1]},
        17,
        [17],
    ],
)
def test_other_values_in_metadata_still_fail(metadata: object) -> None:
    assert not static_check(metadata=metadata).ok


@pytest.mark.parametrize(
    "payload",
    [{"amount": "abc"}, {"amount": "500"}, {"amount": 1.5}, {"description": 17}, {"currency": 1}],
)
def test_all_other_fields_stay_strict(payload: dict) -> None:
    assert not static_check(**payload).ok
    assert not static_check(**payload, metadata={"order": 17}).ok


def test_only_text_fields_of_metadata_accept_a_number() -> None:
    flag = {"type": "object", "properties": {"flag": {"type": "boolean"}}}
    assert not static_check(schema={"metadata": flag}, metadata={"flag": 17}).ok
    other = {"type": "object", "additionalProperties": {"type": "string"}}
    assert not static_check(schema={"shipping": other}, shipping={"order": 17}).ok


def test_only_stripe_sends_text() -> None:
    assert not static_check(sdk="openai", metadata={"order": 17}).ok


@pytest.mark.parametrize(
    ("argument", "ok"),
    [
        ('metadata={"order": 17}', True),
        ('metadata={"order": [17]}', False),
        ("description=17", False),
    ],
)
def test_real_migration(argument: str, ok: bool, tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    source = (
        "import stripe\n\n\ndef pay(tok):\n    return stripe.PaymentIntent.create("
        f'amount=500, currency="usd", source=tok, {argument})\n'
    )
    repo, plan = migrated_repo(tmp_path, PAYMENT, {"app.py": source})
    sent = {"amount": "500", "currency": "usd", "payment_method": "pm", "metadata[order]": "17"}
    entry = {"method": "POST", "url": "https://api.stripe.com/v1/payment_intents", "body": sent}
    result = run_l3(
        spec=load_spec(PAYMENT), plan=plan, patched_repo=repo, target_python=stripe_py,
        recorded_requests=[{**entry, "encoding": "form"}],
    )  # fmt: skip
    assert result.ok is ok, result.checks
    if ok:  # the number in the code and the text in the recording are the same value
        assert plan.call_ids[0] in {c.call_id for c in result.checks if c.method == "recorded_http"}
