"""A recording that a call outside the plan could have sent never vouches for a planned call."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.verify.l3_contract import run_l3
from tests.test_l3_hardening import (
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)

PAYMENT = "stripe-paymentintent-source-rename"
APP = (
    "import stripe\n\n\ndef pay(cus, tok):\n"
    '    return stripe.PaymentIntent.create(amount=500, currency="usd", source=tok)\n'
)
BODY = {"amount": "500", "currency": "usd", "payment_method": "pm_1"}


def linked(tmp_path: Path, python: Path, extra: str, *, name: str = "other.py") -> bool:
    """Whether the recording is attributed to the planned call when `extra` is also in the repo."""
    files = {"app.py": APP, name: extra}
    repo, plan = migrated_repo(tmp_path, PAYMENT, files)
    assert len(plan.call_ids) == 1
    entry = {"method": "POST", "url": "https://api.stripe.com/v1/payment_intents", "body": BODY}
    result = run_l3(
        spec=load_spec(PAYMENT),
        plan=plan,
        patched_repo=repo,
        target_python=python,
        recorded_requests=[{**entry, "encoding": "form"}],
    )
    (check,) = [c for c in result.checks if c.method == "recorded_http"]
    assert check.ok
    assert check.call_id in {plan.call_ids[0], "recorded_http:0"}
    return check.call_id == plan.call_ids[0]


HEAD = "import requests\nimport stripe\n\nHOST = 'https://api.stripe.com'\n\n\ndef f(x, pm, tok, **kw):\n    "
SAME = 'amount=500, currency="usd", payment_method=pm'


@pytest.mark.parametrize(
    "line",
    [
        f"stripe.PaymentIntent.create({SAME})",
        f"stripe.PaymentIntent.create({SAME}, description=x)",  # None is left out by the SDK
        "stripe.PaymentIntent.create(**kw)",
        "stripe.PaymentIntent.create(amount=500, **kw)",
        f"stripe.PaymentIntent.create_async({SAME})",
        f"x.v1.payment_intents.create(params=dict({SAME}))",
        f"x.v1.payment_intents.create(dict({SAME}))",
        "x.create(**kw)",
        f"getattr(stripe, 'PaymentIntent').create({SAME})",
        f"getattr(stripe.PaymentIntent, 'create')({SAME})",
        "getattr(stripe.PaymentIntent, x)(**kw)",
        "x(stripe.PaymentIntent.create, **kw)",
        f"requests.post('https://api.stripe.com/v1/payment_intents', data=dict({SAME}))",
        "requests.post(HOST + x, data=kw)",
        "requests.request('POST', f'{HOST}/v1/payment_intents', data=kw)",
        "x.send(tok)",
    ],
)
@pytest.mark.parametrize("name", ["other.py", "test_other.py"])
def test_a_call_outside_the_plan_that_may_have_sent_it_prevents_the_link(
    line: str,
    name: str,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    assert not linked(tmp_path, stripe_py, f"{HEAD}return {line}\n", name=name)


@pytest.mark.parametrize(
    "line",
    [
        "None",
        'stripe.PaymentIntent.create(amount=700, currency="usd", payment_method=pm)',
        'stripe.PaymentIntent.create(amount=500, currency="usd")',
        f'stripe.PaymentIntent.create({SAME}, description="always sent")',
        "stripe.PaymentIntent.create(amount=700, **kw)",
        "stripe.Customer.create(**kw)",
        "stripe.PaymentIntent.retrieve(x)",
        'x.objects.create(name="Ada")',
        "requests.post('https://example.com/pay', data=kw)",
        "requests.get(x)",
        "x.post('/pay', kw)",
    ],
)
def test_a_call_that_cannot_have_sent_it_keeps_the_link(
    line: str,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    assert linked(tmp_path, stripe_py, f"{HEAD}return {line}\n")
