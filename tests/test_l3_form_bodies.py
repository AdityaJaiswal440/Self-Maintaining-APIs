"""Stripe sends form data, where every value is text. L3 decodes it using the schema."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from patchwright.recorder_plugin.patchwright_recorder import read_recorded_requests
from patchwright.schemas import ChangeSpec
from patchwright.verify import l3_contract
from patchwright.verify.l3_contract import run_l3
from tests.test_l3_hardening import (
    load_spec,
    migrated_repo,
    stripe_py,  # noqa: F401 - fixture
)

PAYMENT = "stripe-paymentintent-source-rename"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["amount"],
    "properties": {
        "amount": {"type": "integer", "minimum": 1},
        "rate": {"type": "number"},
        "confirm": {"type": "boolean"},
        "note": {"type": "string"},
        "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
        "expand": {"type": "array", "items": {"type": "string"}},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"quantity": {"type": "integer"}, "price": {"type": "string"}},
            },
        },
        "limit": {"anyOf": [{"type": "integer"}, {"enum": ["none"]}]},
        "days": {"type": ["integer", "null"]},
    },
}


def spec_with(schema: dict[str, Any]) -> ChangeSpec:
    spec = load_spec(PAYMENT)
    delta = spec.contract_schema_delta.model_copy(update={"request_body_schema": schema})
    return spec.model_copy(update={"contract_schema_delta": delta})


def check(body: Any, encoding: str = "form"):
    entry = {
        "method": "POST",
        "url": "https://api.stripe.com/v1/payment_intents",
        "body": body,
        "encoding": encoding,
    }
    (result,) = l3_contract._validate_recorded_requests([entry], spec_with(SCHEMA), [])
    return result


GOOD = {
    "integer": {"amount": "500"},
    "number": {"amount": "1", "rate": "2.5"},
    "number-without-point": {"amount": "1", "rate": "-3"},
    "boolean-true": {"amount": "1", "confirm": "true"},
    "boolean-false": {"amount": "1", "confirm": "false"},
    "text-that-looks-like-a-number": {"amount": "1", "note": "500"},
    "metadata": {"amount": "1", "metadata[order]": "17", "metadata[a b]": "true"},
    "indexed-list": {"amount": "1", "expand[0]": "a", "expand[1]": "b"},
    "bracket-list": {"amount": "1", "expand[]": ["a", "b"]},
    "bracket-list-with-one-item": {"amount": "1", "expand[]": "a"},
    "list-of-objects": {"amount": "1", "items[0][quantity]": "2", "items[0][price]": "p"},
    "one-of-several-types": {"amount": "1", "limit": "none"},
    "one-of-several-types-integer": {"amount": "1", "limit": "3"},
    "nullable-integer": {"amount": "1", "days": "4"},
}


@pytest.mark.parametrize("name", GOOD)
def test_correct_form_data_passes(name: str) -> None:
    result = check(GOOD[name])
    assert result.ok, result.detail


BAD = {
    "word-for-integer": {"amount": "abc"},
    "empty-integer": {"amount": ""},
    "decimal-for-integer": {"amount": "5.5"},
    "integer-with-spaces": {"amount": " 5 "},
    "integer-with-underscore": {"amount": "5_0"},
    "non-ascii-digits": {"amount": "٥"},
    "below-minimum": {"amount": "0"},
    "repeated-scalar": {"amount": ["5", "6"]},
    "word-for-boolean": {"amount": "1", "confirm": "yes"},
    "number-for-boolean": {"amount": "1", "confirm": "1"},
    "nan": {"amount": "1", "rate": "nan"},
    "infinity": {"amount": "1", "rate": "1e999"},
    "unknown-field": {"amount": "1", "source": "tok"},
    "unknown-nested-field": {"amount": "1", "source[id]": "tok"},
    "unknown-field-in-list-item": {"amount": "1", "items[0][colour]": "red"},
    "wrong-type-in-list-item": {"amount": "1", "items[0][quantity]": "two"},
    "too-deep-metadata": {"amount": "1", "metadata[a][b]": "x"},
    "plain-value-for-an-object": {"amount": "1", "metadata": "x"},
    "nested-value-for-a-scalar": {"amount[x]": "1"},
    "scalar-and-nested-at-once": {"amount": "1", "metadata": "x", "metadata[a]": "b"},
    "gap-in-list": {"amount": "1", "expand[0]": "a", "expand[2]": "c"},
    "broken-brackets": {"amount": "1", "metadata[a": "b"},
    "missing-required": {"note": "x"},
}


@pytest.mark.parametrize("name", BAD)
def test_wrong_form_data_still_fails(name: str) -> None:
    result = check(BAD[name])
    assert not result.ok


def test_json_bodies_are_not_converted() -> None:
    """In JSON, "500" really is text, so it is wrong for an integer."""
    assert not check({"amount": "500"}, encoding="json").ok
    assert check({"amount": 500}, encoding="json").ok


# ---------- what the real SDK sends ----------
APP = (
    "import stripe\n\n\ndef pay(cus, tok):\n"
    '    return stripe.PaymentIntent.create(amount=500, currency="usd", customer=cus, source=tok,\n'
    '                                       confirm=True, metadata={"order": "17"})\n'
)


def record_real_sdk(tmp_path: Path, python: Path, repo: Path, call: str) -> list[dict]:
    """Run `call` with the recorder plugin's hooks active, outside pytest."""
    out = tmp_path / "rec.jsonl"
    plugin = Path("src/patchwright/recorder_plugin").resolve()
    script = (
        "import types, patchwright_recorder as r; r.pytest_configure(types.SimpleNamespace())\n"
        f"import stripe, app; stripe.api_key = 'k'; {call}\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": f"{plugin}{os.pathsep}{repo}",
        "PATCHWRIGHT_RECORDER_STUB": "1",
        "PATCHWRIGHT_RECORDER_OUT": str(out),
    }
    subprocess.run([str(python), "-c", script], check=True, env=env, capture_output=True)
    return read_recorded_requests(out)


def test_correct_payment_migration_passes_with_its_own_recording(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    repo, plan = migrated_repo(tmp_path, PAYMENT, {"app.py": APP})
    recorded = record_real_sdk(tmp_path, stripe_py, repo, "app.pay('cus_1', 'pm_1')")
    assert recorded[0]["encoding"] == "form"
    assert recorded[0]["body"]["amount"] == "500", json.dumps(recorded[0]["body"])
    result = run_l3(
        spec=load_spec(PAYMENT), plan=plan, patched_repo=repo, target_python=stripe_py,
        recorded_requests=recorded,
    )  # fmt: skip
    assert result.ok, [c for c in result.checks if not c.ok]
    (seen,) = [c for c in result.checks if c.method == "recorded_http"]
    assert seen.call_id == plan.call_ids[0]


def test_really_wrong_recorded_value_blocks_the_migration(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    source = APP.replace("def pay(cus, tok)", "def pay(cus, tok, amt)").replace("=500", "=amt")
    repo, plan = migrated_repo(tmp_path, PAYMENT, {"app.py": source})
    recorded = record_real_sdk(tmp_path, stripe_py, repo, "app.pay('cus_1', 'pm_1', '5 dollars')")
    result = run_l3(
        spec=load_spec(PAYMENT), plan=plan, patched_repo=repo, target_python=stripe_py,
        recorded_requests=recorded,
    )  # fmt: skip
    assert not result.ok
    assert result.uncovered_call_ids == plan.call_ids
