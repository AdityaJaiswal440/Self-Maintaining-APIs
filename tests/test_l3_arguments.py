"""L3 checks positional arguments and dicts passed to a call as strictly as keyword arguments."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.schemas.models import ChangeSpec
from patchwright.verify.l3 import L3Result, run_l3
from tests.test_l3_hardening import (
    INVOICE,
    STRIPE_CLIENT,
    assert_accounted,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)

SOURCE = (
    'import stripe\n\nstripe.api_key = "sk"\n\n\n'
    "def m(e, x, fill, opts):\n    return stripe.Customer.create(email=e)\n"
)
MIGRATED = '    return client.v1.customers.create(params={"email": e})\n'


def check(tmp_path: Path, python: Path, body: str, spec: ChangeSpec | None = None) -> L3Result:
    """L3 on the migrated file with the body of `m` replaced. The planned lines stay in place."""
    repo, plan = migrated_repo(tmp_path, STRIPE_CLIENT, {"c.py": SOURCE})
    path = repo / "c.py"
    text = path.read_text(encoding="utf-8")
    assert MIGRATED in text
    # Everything goes on the planned line, so that only the arguments differ from the plan.
    path.write_text(text.replace(MIGRATED, f"    {body}\n"), encoding="utf-8")
    spec = spec or load_spec(STRIPE_CLIENT)
    result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=python)
    assert_accounted(plan, result)
    return result


@pytest.mark.parametrize(
    "arguments",
    [
        '{"email": e, "bogus": 1}',
        '{"email": 17}',
        '{"email": e}, {"idempotency_key": "k"}, 3',
        "*opts",
        "x",
        "fill(e)",
        '{**x, "email": e}',
        '{"email": e}, params={"email": e}',
        "params=x",
        'params={"email": 17}',
        "params=dict(email=e, bogus=1)",
        "{e: 1}",
        # In `params` these are sent to Stripe as data, and the option has no effect.
        'params={"email": e, "idempotency_key": "k"}',
        'params={"email": e, "stripe_account": "acct_1"}',
        'params={"email": e, "stripe_version": "2022-11-15"}',
        '{"email": e, "api_key": x}',
    ],
)
def test_bad_or_unknown_arguments_fail(arguments: str, tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    result = check(tmp_path, stripe_py, f"return client.v1.customers.create({arguments})")
    assert not result.ok
    assert result.uncovered_call_ids


@pytest.mark.parametrize(
    "arguments",
    [
        '{"email": e}',
        '{"email": e}, {"idempotency_key": "k"}',
        "dict(email=e)",
        "",
        "None",
        '{**{"name": "Ada"}, "email": e}',
        'params={"email": e}, options={"idempotency_key": "k"}',
    ],
)
def test_good_arguments_pass(arguments: str, tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    result = check(tmp_path, stripe_py, f"return client.v1.customers.create({arguments})")
    assert result.ok, [c for c in result.checks if not c.ok]


def test_expand_in_params_is_not_a_misplaced_option(tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    # The short request schema of this spec does not list `expand`, so it is left out here.
    spec = load_spec(STRIPE_CLIENT).model_copy(update={"contract_schema_delta": None})
    body = 'return client.v1.customers.create(params={"email": e, "expand": ["tax"]})'
    result = check(tmp_path, stripe_py, body, spec)
    assert result.ok, [c for c in result.checks if not c.ok]


CALL = "return client.v1.customers.create({})"


@pytest.mark.parametrize("form", ["body", "params=body"])
@pytest.mark.parametrize(
    ("before", "ok"),
    [
        ('body = {"email": e}', True),
        ('body = {"email": e}; body["name"] = "Ada"', True),
        ('body = {"email": e}; print(body); body.update(name="Ada")', True),
        ('body = {"email": e}; body["bogus"] = 1', False),
        ('body = {"email": e}; body.update(bogus=1)', False),
        ('body = {"email": e}; body.update(x)', False),
        ('body = {"email": e}; body |= x', False),
        ('body = {"email": e}; other = body; other["bogus"] = 1', False),
        ('body = {"email": e}; fill(body)', False),
        ('body = {"email": e}; body[x] = 1', False),
        ('body = {"bogus": 1}; body = {"email": e}', True),
        ('body = {"email": e}; body = x', False),
    ],
)
def test_dict_built_before_the_call(
    before: str,
    ok: bool,
    form: str,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    result = check(tmp_path, stripe_py, f"{before}; {CALL.format(form)}")
    assert result.ok is ok, result.checks


def test_request_options_are_allowed_as_keyword_arguments(tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    source = (
        "import stripe\n\n\ndef m(c, k):\n    return stripe.Invoice.create(\n"
        '        customer=c, billing="send_invoice", idempotency_key=k, stripe_account="acct_1", api_key=k\n'
        "    )\n"
    )
    repo, plan = migrated_repo(tmp_path, INVOICE, {"b.py": source})
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert plan.call_ids and result.ok, [c for c in result.checks if not c.ok]
