"""A recording is only checked against a spec if host, method and the exact path match."""

from __future__ import annotations

import pytest

from patchwright.recorder_plugin.patchwright_recorder import _is_target_url
from patchwright.schemas import ChangeSpec
from patchwright.verify import l3_contract
from tests.test_l3_hardening import INVOICE, OPENAI_V1, load_spec

WRONG_BODY = {"nonsense": True}  # fails the schema, so a check appears iff the endpoint matches


def checks(
    url: str, method: str = "POST", spec_id: str = INVOICE, spec: ChangeSpec | None = None
) -> list:
    entry = {"method": method, "url": url, "body": WRONG_BODY, "encoding": "json"}
    return l3_contract._validate_recorded_requests([entry], spec or load_spec(spec_id), [])


@pytest.mark.parametrize(
    "url",
    [
        "https://api.stripe.com/v1/invoices",
        "https://api.stripe.com:443/v1/invoices",
        "https://API.stripe.com/v1/invoices",
        "https://api.stripe.com/v1/invoices?expand[]=customer",
    ],
)
def test_the_exact_endpoint_is_checked_and_a_bad_body_fails(url: str) -> None:
    (check,) = checks(url)
    assert not check.ok


@pytest.mark.parametrize(
    "url",
    [
        "https://api.stripe.com/v1/invoices/in_1/pay",
        "https://api.stripe.com/v1/invoices/in_1/finalize",
        "https://api.stripe.com/v1/invoices/in_1",
        "https://api.stripe.com/v1/invoices_items",
        "https://api.stripe.com/v2/v1/invoices",
        "https://api.stripe.com/v1/customers?next=/v1/invoices",
        "https://api.openai.com/v1/invoices",
        "https://api.stripe.com.evil.example/v1/invoices",
        "https://proxy.example/v1/invoices?to=api.stripe.com",
        "",
    ],
)
def test_other_endpoints_are_ignored(url: str) -> None:
    assert checks(url) == []


@pytest.mark.parametrize("method", ["GET", "DELETE", ""])
def test_other_methods_are_ignored(method: str) -> None:
    assert checks("https://api.stripe.com/v1/invoices", method=method) == []


def test_openai_endpoint_matches_its_own_host_only() -> None:
    assert len(checks("https://api.openai.com/v1/chat/completions", spec_id=OPENAI_V1)) == 1
    assert checks("https://api.stripe.com/v1/chat/completions", spec_id=OPENAI_V1) == []


@pytest.mark.parametrize("missing", ["path", "http_method"])
def test_spec_without_a_full_endpoint_matches_nothing(missing: str) -> None:
    spec = load_spec(INVOICE)
    delta = spec.contract_schema_delta.model_copy(update={missing: None})
    partial = spec.model_copy(update={"contract_schema_delta": delta})
    assert checks("https://api.stripe.com/v1/invoices", spec=partial) == []


def test_path_parameter_matches_exactly_one_segment() -> None:
    spec = load_spec(INVOICE)
    path = "/v1/invoices/{invoice}/pay"
    delta = spec.contract_schema_delta.model_copy(update={"path": path})
    pay = spec.model_copy(update={"contract_schema_delta": delta})
    assert len(checks("https://api.stripe.com/v1/invoices/in_1/pay", spec=pay)) == 1
    assert checks("https://api.stripe.com/v1/invoices/a/b/pay", spec=pay) == []
    assert checks("https://api.stripe.com/v1/invoices//pay", spec=pay) == []


def test_recorder_only_stubs_the_real_hosts() -> None:
    assert _is_target_url("https://api.stripe.com/v1/invoices")
    assert not _is_target_url("https://proxy.example/x?to=api.stripe.com")
    assert not _is_target_url("https://api.stripe.com.evil.example/x")
