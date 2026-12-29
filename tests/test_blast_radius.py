"""Tests for deterministic blast-radius classification and cross-boundary suppression."""

from __future__ import annotations

from pathlib import Path

from patchwright.blast import build_migration_scaffold, classify_blast_radius
from patchwright.discovery import PythonAdapter
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import BlastClass, BlastRadiusAssessment
from patchwright.scoping.evaluator import build_repo_snapshot, evaluate_applicability


def test_charges_to_paymentintents_unconditionally_suppressed_even_backend_only(
    tmp_path: Path,
) -> None:
    specs = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-charges-to-paymentintents"]
    )
    spec = specs[0]
    (tmp_path / "requirements.txt").write_text("stripe==11.0.0\n", encoding="utf-8")
    (tmp_path / "pay.py").write_text(
        'import stripe\n\nstripe.Charge.create(amount=500, currency="usd", source="tok_visa")\n',
        encoding="utf-8",
    )

    snapshot = build_repo_snapshot(tmp_path)
    dec = evaluate_applicability(snapshot, spec)
    disc = PythonAdapter().discover(tmp_path, [spec])

    called = False

    def _never_should_call(*_args):
        nonlocal called
        called = True
        return BlastRadiusAssessment(
            verdict=BlastClass.AUTO_PR_SAFE,
            decided_by="llm_tiebreak",
            llm_confidence=0.99,
            rationale="should never run",
        )

    assessment = classify_blast_radius(
        repo_root=tmp_path,
        spec=spec,
        discovery=disc,
        scoping_decision=dec,
        tie_breaker=_never_should_call,
    )
    assert assessment.verdict == BlastClass.GUIDED_ISSUE_ONLY
    assert assessment.decided_by == "spec"
    assert called is False
    scaffold = build_migration_scaffold(spec)
    assert "stripe.Charge.create" in scaffold
    assert "stripe.PaymentIntent.create" in scaffold


def test_webhook_and_frontend_signals_escalate_localized_spec_to_guided_issue(
    tmp_path: Path,
) -> None:
    specs = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-invoice-billing-rename"]
    )
    spec = specs[0]
    (tmp_path / "requirements.txt").write_text("stripe==11.0.0\n", encoding="utf-8")
    (tmp_path / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_1", billing="charge_automatically")\n',
        encoding="utf-8",
    )
    (tmp_path / "checkout.js").write_text(
        'const token = "tok_visa";\nstripe.createToken(card);\n',
        encoding="utf-8",
    )
    (tmp_path / "routes.py").write_text(
        'import stripe\n\ndef webhook(payload, sig):\n    return stripe.Webhook.construct_event(payload, sig, "whsec_1")\n',
        encoding="utf-8",
    )

    snapshot = build_repo_snapshot(tmp_path)
    dec = evaluate_applicability(snapshot, spec)
    disc = PythonAdapter().discover(tmp_path, [spec])
    assessment = classify_blast_radius(
        repo_root=tmp_path, spec=spec, discovery=disc, scoping_decision=dec
    )

    assert assessment.verdict == BlastClass.GUIDED_ISSUE_ONLY
    assert assessment.decided_by == "heuristic"
    kinds = {s.kind for s in assessment.signals}
    assert {"frontend", "webhook"} <= kinds


def test_clean_localized_stripe_usage_is_auto_pr_safe(tmp_path: Path) -> None:
    specs = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-invoice-billing-rename"]
    )
    spec = specs[0]
    (tmp_path / "requirements.txt").write_text("stripe==11.0.0\n", encoding="utf-8")
    (tmp_path / "billing.py").write_text(
        'import stripe\n\nstripe.Invoice.create(customer="cus_1", billing="charge_automatically")\n',
        encoding="utf-8",
    )

    snapshot = build_repo_snapshot(tmp_path)
    dec = evaluate_applicability(snapshot, spec)
    disc = PythonAdapter().discover(tmp_path, [spec])
    assessment = classify_blast_radius(
        repo_root=tmp_path, spec=spec, discovery=disc, scoping_decision=dec
    )
    assert assessment.verdict == BlastClass.AUTO_PR_SAFE


def test_raw_http_and_untraceable_model_route_to_guided_issue(tmp_path: Path) -> None:
    # Raw HTTP on Stripe
    st_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-charges-to-paymentintents"]
    )[0]
    # Test non-cross-boundary raw HTTP escalation using invoice spec
    inv_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-invoice-billing-rename"]
    )[0]
    (tmp_path / "requirements.txt").write_text("stripe==11.0.0\n", encoding="utf-8")
    (tmp_path / "raw_pay.py").write_text(
        'import requests\n\nrequests.post("https://api.stripe.com/v1/invoices", data={"customer": "cus_1"})\n',
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(tmp_path, [inv_spec])
    assessment = classify_blast_radius(repo_root=tmp_path, spec=inv_spec, discovery=disc)
    assert assessment.verdict == BlastClass.GUIDED_ISSUE_ONLY
    assert assessment.decided_by == "heuristic"
    assert st_spec.spec_id == "stripe-charges-to-paymentintents"

    # Untraceable model= in OpenAI (O10 pattern)
    oa_dir = tmp_path / "oa"
    oa_dir.mkdir()
    (oa_dir / "requirements.txt").write_text("openai==1.30.0\n", encoding="utf-8")
    (oa_dir / "chat.py").write_text(
        'import os\nfrom openai import OpenAI\nclient = OpenAI()\nclient.chat.completions.create(model=os.environ["MODEL_NAME"], messages=[])\n',
        encoding="utf-8",
    )
    oa_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-model-retire-gpt-4-0613"]
    )[0]
    oa_disc = PythonAdapter().discover(oa_dir, [oa_spec])
    oa_assess = classify_blast_radius(repo_root=oa_dir, spec=oa_spec, discovery=oa_disc)
    assert oa_assess.verdict == BlastClass.GUIDED_ISSUE_ONLY


def test_build_migration_scaffold_model_swap_and_api_version_pin() -> None:
    model_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-model-retire-gpt-4-0613"]
    )[0]
    model_scaffold = build_migration_scaffold(model_spec)
    assert 'model="gpt-4-0613"' in model_scaffold
    assert 'model="gpt-4o"' in model_scaffold
    assert "gpt-4o(gpt-4o=" not in model_scaffold

    pin_spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["stripe-api-version-pin"]
    )[0]
    pin_scaffold = build_migration_scaffold(pin_spec)
    assert 'stripe.api_version = "2024-06-20"' in pin_scaffold
    assert 'Stripe-Version: "2024-06-20"' in pin_scaffold
