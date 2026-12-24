"""When the patch removes stripe.api_key / openai.api_key, no other call may still need it."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.verify.l3_contract import L3Result, run_l3
from tests.test_l3_hardening import (
    OPENAI_V1,
    STRIPE_CLIENT,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)

STRIPE = (
    'import stripe\n\nstripe.api_key = "sk"\n\n\n'
    "def add(e):\n    return stripe.Customer.create(email=e)\n\n\n"
)
OPENAI = (
    'import openai\n\nopenai.api_key = "k"\n\n\ndef ask(q):\n'
    '    return openai.ChatCompletion.create(model="gpt-4o", messages=q)\n\n\n'
)
HEAD = "import stripe\nfrom stripe import Customer\n\n\ndef get(i, key, run, opt=None, **kw):\n    "


def check(tmp_path: Path, python: Path, spec_id: str, files: dict[str, str]) -> L3Result:
    repo, plan = migrated_repo(tmp_path, spec_id, files)
    return run_l3(spec=load_spec(spec_id), plan=plan, patched_repo=repo, target_python=python)


NEEDS_KEY = [
    "return stripe.Customer.retrieve(i)",
    "return Customer.list(limit=3)",
    "return stripe.checkout.Session.create(mode='payment')",
    "return stripe.Customer(i)",
    "return stripe.raw_request('get', '/v1/customers')",
    "return run(stripe.Customer.retrieve, i)",
    "return run(stripe.Customer)",
    "return {'c': stripe.Customer}[i]",
    "return getattr(stripe, 'Customer').retrieve(i)",
    "return getattr(stripe, key).retrieve(i)",
    "return stripe.Customer.retrieve(i, **kw)",
    "return stripe.Customer.retrieve(i, api_key=None)",
    "return stripe.Customer.retrieve(i, api_key=opt)",
]


@pytest.mark.parametrize("line", NEEDS_KEY)
@pytest.mark.parametrize("same_file", [True, False], ids=["same-file", "other-file"])
def test_a_module_level_call_that_needs_the_removed_key_fails(
    line: str,
    same_file: bool,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    if same_file:
        body = HEAD.replace("import stripe\n", "", 1) + line + "\n"
        files, name = {"app.py": STRIPE + body}, "app.py"
    else:
        files, name = {"app.py": STRIPE, "other.py": f"{HEAD}{line}\n"}, "other.py"
    result = check(tmp_path, stripe_py, STRIPE_CLIENT, files)
    assert not result.ok
    found = [c for c in result.checks if c.call_id.startswith(f"leftover:{name}:")]
    assert any("stripe.api_key" in c.detail for c in found), result.checks


@pytest.mark.parametrize(
    "line",
    [
        "return stripe.Customer.retrieve(i, api_key=key)",
        "return stripe.Customer.retrieve(i, **{'api_key': key})",
        "return stripe.Webhook.construct_event(i, key, 'whsec')",
        "return isinstance(i, stripe.Customer)",
        "raise stripe.CardError('m', 'p', 'c')",
        "return stripe.StripeClient(key).v1.customers.retrieve(i)",
        "x: stripe.Customer = i; return x",
        "return stripe.VERSION",
    ],
)
def test_code_that_does_not_need_the_key_passes(
    line: str,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    files = {"app.py": STRIPE, "other.py": f"{HEAD}{line}\n"}
    result = check(tmp_path, stripe_py, STRIPE_CLIENT, files)
    assert result.ok, [c for c in result.checks if not c.ok]


def test_test_code_is_not_checked(tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    files = {"app.py": STRIPE, "test_app.py": f"{HEAD}{NEEDS_KEY[0]}\n"}
    assert check(tmp_path, stripe_py, STRIPE_CLIENT, files).ok


def test_nothing_is_reported_when_the_patch_keeps_the_key(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    source = (
        'import stripe\n\nstripe.api_key = "sk"\n\n\ndef bill(c):\n'
        '    stripe.Customer.retrieve(c)\n    return stripe.Invoice.create(customer=c, billing="send_invoice")\n'
    )
    assert check(tmp_path, stripe_py, "stripe-invoice-billing-rename", {"app.py": source}).ok


@pytest.mark.parametrize(
    ("line", "ok"),
    [
        ("return openai.embeddings.create(model='m', input=q)", False),
        ("return openai.Embedding.create(model='m', input=q)", False),
        ("return run(openai.models.list)", False),
        ("return openai.Embedding.create(model='m', input=q, api_key=key)", True),
        ("return openai.OpenAI(api_key=key).embeddings.create(model='m', input=q)", True),
        ("raise openai.APIError('m', q, body=None)", True),
        ("return openai.types.Embedding(q)", True),
    ],
)
def test_openai(line: str, ok: bool, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    files = {"app.py": OPENAI, "other.py": f"import openai\n\n\ndef f(q, key, run):\n    {line}\n"}
    result = check(tmp_path, openai_py, OPENAI_V1, files)
    assert result.ok is ok, result.checks
