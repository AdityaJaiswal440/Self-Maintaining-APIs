"""Unit tests for Phase 2 context-aware Python discovery (FR-06 through FR-09)."""

from pathlib import Path

from patchwright.discovery import PythonAdapter
from patchwright.registry import load_specs_from_registry
from patchwright.schemas import (
    BlastRadiusHints,
    ChangeSpec,
    CodemodRule,
    RuleKind,
    Severity,
    Vendor,
)


def _stripe_spec() -> ChangeSpec:
    return ChangeSpec(
        spec_id="stripe-charges-to-paymentintents",
        vendor=Vendor.STRIPE,
        sdk_package="stripe",
        title="Charges -> PaymentIntents",
        severity=Severity.MANDATORY_BREAKING,
        affected_sdk_range=">=2.0.0",
        target_sdk_range=">=2.0.0",
        blast_radius_hints=BlastRadiusHints(cross_boundary=True),
        deterministic_codemod_rule=[
            CodemodRule(
                rule_id="st-001",
                kind=RuleKind.RENAME_ATTR_PATH,
                match_symbol="stripe.Charge.create",
                new_symbol="stripe.PaymentIntent.create",
                preconditions=["NEVER_AUTOAPPLY"],
            )
        ],
    )


def test_aliases_client_instances_and_self_client_resolution(tmp_path: Path) -> None:
    specs = load_specs_from_registry(Path("registry/index.json"))
    (tmp_path / "service.py").write_text(
        """
import openai as ai
from openai import OpenAI as OAI
from openai import ChatCompletion as CC
from openai.error import RateLimitError as RL

def get_oai():
    return OAI()

class ChatService:
    def __init__(self) -> None:
        self.client = OAI()

    def ask_v1_clean(self):
        # Already migrated -> must NOT be flagged by max_tokens or gpt-4-0613 rules
        return self.client.chat.completions.create(model="gpt-4o", max_completion_tokens=100)

    def ask_v1_legacy_param(self):
        return self.client.chat.completions.create(model="gpt-4o", max_tokens=50)

    def ask_v0_alias(self):
        try:
            return CC.create(engine="gpt-4", messages=[])
        except RL:
            return ai.ChatCompletion.create(model="gpt-4-0613", messages=[])

def ask_factory():
    c = get_oai()
    return c.chat.completions.create(model="gpt-4-0613", messages=[])
""",
        encoding="utf-8",
    )

    report = PythonAdapter().discover(tmp_path, specs)
    symbols = [s.symbol_path for s in report.call_sites]
    assert "openai.error.RateLimitError" in symbols
    assert symbols.count("openai.ChatCompletion.create") == 2
    assert (
        symbols.count("openai.OpenAI.chat.completions.create") == 2
    )  # ask_v1_legacy_param + ask_factory
    # ask_v1_clean (line 15) must NOT appear
    assert not any(s.span.start_line == 15 for s in report.call_sites)


def test_bare_import_openai_without_error_submodule_not_flagged_by_oa003(tmp_path: Path) -> None:
    specs = load_specs_from_registry(Path("registry/index.json"))
    (tmp_path / "clean_v1.py").write_text(
        "import openai\n\nclient = openai.OpenAI()\nclient.chat.completions.create(model='gpt-4o', messages=[])\n",
        encoding="utf-8",
    )
    report = PythonAdapter().discover(tmp_path, specs)
    assert report.call_sites == []


def test_two_hop_wrapper_chain_and_raw_http_and_unparseable(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text(
        """
import stripe as st

class BillingGateway:
    def process_payment(self, **payload):
        return st.Charge.create(**payload)
""",
        encoding="utf-8",
    )
    (tmp_path / "checkout.py").write_text(
        """
from gateway import BillingGateway

def checkout_order(**kwargs):
    gw = BillingGateway()
    return gw.process_payment(**kwargs)
""",
        encoding="utf-8",
    )
    (tmp_path / "raw_client.py").write_text(
        """
import requests
STRIPE_URL = "https://api.stripe.com/v1/charges"

def charge_raw(data):
    return requests.post(STRIPE_URL, data=data)
""",
        encoding="utf-8",
    )
    (tmp_path / "broken.py").write_text("def bad(:\n", encoding="utf-8")

    report = PythonAdapter().discover(tmp_path, [_stripe_spec()])
    assert len(report.unparseable_files) == 1
    assert report.unparseable_files[0]["file"] == "broken.py"

    gw_site = next(s for s in report.call_sites if s.span.file == "gateway.py")
    assert gw_site.symbol_path == "stripe.Charge.create"
    assert "gateway.BillingGateway.process_payment" in gw_site.wrapper_chain
    assert gw_site.is_dynamic_kwargs is True
    assert gw_site.dynamic_trace_resolved is False
    assert gw_site.confidence < 0.80

    raw_site = next(s for s in report.call_sites if s.span.file == "raw_client.py")
    assert raw_site.raw_http is True
    assert raw_site.confidence <= 0.60


def test_dynamic_kwargs_three_hop_dict_tracing(tmp_path: Path) -> None:
    specs = load_specs_from_registry(Path("registry/index.json"))
    (tmp_path / "chat.py").write_text(
        """
from openai import OpenAI

client = OpenAI()

def send():
    base = {"model": "gpt-4o"}
    opts = {**base, "max_tokens": 128}
    payload = opts
    return client.chat.completions.create(**payload)
""",
        encoding="utf-8",
    )

    report = PythonAdapter().discover(tmp_path, specs)
    assert len(report.call_sites) == 1
    site = report.call_sites[0]
    assert site.is_dynamic_kwargs is True
    assert site.dynamic_trace_resolved is True
    assert set(site.kwargs_dynamic_names) == {"model", "max_tokens"}
    assert site.confidence == 1.0
    assert site.call_id in report.dynamic_origin_spans


def test_star_import_and_same_line_calls_and_global_configs(tmp_path: Path) -> None:
    specs = load_specs_from_registry(Path("registry/index.json"))
    (tmp_path / "config.py").write_text(
        'import openai\nopenai.api_key = "sk-test"\n', encoding="utf-8"
    )
    (tmp_path / "star.py").write_text(
        """
from openai import *

def pair():
    return ChatCompletion.create(model="gpt-4", messages=[]), ChatCompletion.create(model="gpt-4", messages=[])
""",
        encoding="utf-8",
    )

    report = PythonAdapter().discover(tmp_path, specs)
    assert report.ambiguous_files == ["star.py"]
    assert len(report.global_sdk_configs) == 1
    assert report.global_sdk_configs[0].file == "config.py"
    star_calls = [s for s in report.call_sites if s.span.file == "star.py"]
    assert len(star_calls) == 2
    assert star_calls[0].call_id != star_calls[1].call_id
    assert star_calls[0].confidence == 0.7
