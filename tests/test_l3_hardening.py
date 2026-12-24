"""L3 hardening: every planned call site must be matched to a real post-patch call (Section 6.5)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from patchwright.delivery import apply_patch_plan
from patchwright.discovery import PythonAdapter
from patchwright.patch import apply_proactive_test_sync, build_tier_a_patch_plan
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import ChangeSpec, PatchPlan
from patchwright.verify.l3_contract import L3Result, run_l3

DEV = Path("evals/fixtures/dev")
INVOICE = "stripe-invoice-billing-rename"
STRIPE_CLIENT = "stripe-client-migration"
OPENAI_V1 = "openai-v1-chat-completions"
VALID_CASES = ["S01", "S02", "S03", "S04", "S06", "O01", "O02", "O03", "O04", "O05", "O07"]


def _venv(root: Path, package: str) -> Path:
    venv = root / f"venv-{package}"
    subprocess.run(["uv", "venv", str(venv), "--python", sys.executable, "-q"], check=True)
    pin = {"stripe": "stripe==17.2.0", "openai": "openai==1.55.3"}[package]
    python = venv / "bin" / "python"
    subprocess.run(["uv", "pip", "install", "--python", str(python), pin, "-q"], check=True)
    return python


@pytest.fixture(scope="session")
def stripe_py(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _venv(tmp_path_factory.mktemp("l3-stripe"), "stripe")


@pytest.fixture(scope="session")
def openai_py(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _venv(tmp_path_factory.mktemp("l3-openai"), "openai")


def load_spec(spec_id: str) -> ChangeSpec:
    return load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]


def migrate(repo: Path, spec: ChangeSpec) -> PatchPlan:
    """Run the real Tier-A engine on `repo` and apply its patches in place."""
    discovery = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=discovery)
    plan = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)
    apply_patch_plan(repo, plan)
    return plan


def migrated_repo(tmp_path: Path, spec_id: str, files: dict[str, str]) -> tuple[Path, PatchPlan]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    return repo, migrate(repo, load_spec(spec_id))


def edit(repo: Path, name: str, old: str, new: str) -> None:
    path = repo / name
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not in {text!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def assert_accounted(plan: PatchPlan, result: L3Result) -> None:
    """Every planned call site has a check, or is listed as uncovered."""
    checked = {c.call_id for c in result.checks}
    for call_id in plan.call_ids:
        assert call_id in checked or call_id in result.uncovered_call_ids, call_id


TWO_INVOICES = (
    "import stripe\n\n\n"
    'def first():\n    return stripe.Invoice.create(customer="c1", billing="send_invoice")\n\n\n'
    'def second():\n    return stripe.Invoice.create(customer="c2", billing="send_invoice")\n'
)


# ---------- Task 1: a missed planned call site must fail ----------
def test_one_of_two_planned_calls_rewritten_to_something_unresolvable_fails(
    tmp_path: Path, stripe_py: Path
) -> None:
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": TWO_INVOICES})
    assert len(plan.call_ids) == 2
    edit(
        repo,
        "billing.py",
        'stripe.Invoice.create(customer="c2", collection_method="send_invoice")',
        'getattr(stripe, "Invoice").create(customer="c2", tax_percent=8)',
    )
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    assert len(result.uncovered_call_ids) == 1
    assert result.uncovered_call_ids[0] in plan.call_ids
    assert_accounted(plan, result)
    covered = set(plan.call_ids) - set(result.uncovered_call_ids)
    assert covered and all(c.ok for c in result.checks if c.call_id in covered)


def test_checks_are_attached_to_the_matching_call_not_the_next_plan_id(
    tmp_path: Path, stripe_py: Path
) -> None:
    """The bad call is the FIRST one, so a positional ID hand-out would blame the wrong ID."""
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": TWO_INVOICES})
    edit(
        repo,
        "billing.py",
        'customer="c1", collection_method="send_invoice"',
        'customer="c1", tax_percent=8, collection_method="send_invoice"',
    )
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    first_id, second_id = plan.call_ids
    failing = {c.call_id for c in result.checks if not c.ok}
    assert failing == {first_id}
    assert result.uncovered_call_ids == [first_id]
    assert second_id not in result.uncovered_call_ids


def test_lines_moved_after_patching_fail_closed(tmp_path: Path, stripe_py: Path) -> None:
    source = 'import stripe\n\n\ndef make():\n    return stripe.Invoice.create(customer="c", billing="send_invoice")\n'
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": source})
    text = (repo / "billing.py").read_text(encoding="utf-8")
    (repo / "billing.py").write_text("# one\n# two\n# three\n" + text, encoding="utf-8")
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    assert result.uncovered_call_ids == plan.call_ids
    assert_accounted(plan, result)


def test_two_planned_calls_on_one_line_with_one_survivor_fails_closed(
    tmp_path: Path, stripe_py: Path
) -> None:
    source = (
        "import stripe\n\n\ndef make():\n"
        '    return [stripe.Invoice.create(customer="a", billing="x"), stripe.Invoice.create(customer="b", billing="x")]\n'
    )
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": source})
    assert len(plan.call_ids) == 2
    edit(
        repo,
        "billing.py",
        ', stripe.Invoice.create(customer="b", collection_method="x")',
        ', getattr(stripe, "Invoice").create(customer="b")',
    )
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    assert set(result.uncovered_call_ids) == set(plan.call_ids)


def test_plan_without_pre_patch_evidence_fails_closed(tmp_path: Path, stripe_py: Path) -> None:
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": TWO_INVOICES})
    bare = plan.model_copy(update={"call_site_evidence": []})
    result = run_l3(spec=load_spec(INVOICE), plan=bare, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    assert set(result.uncovered_call_ids) == set(plan.call_ids)


@pytest.mark.parametrize("case_id", VALID_CASES)
def test_every_valid_dev_migration_passes_with_every_planned_id_checked(
    case_id: str, tmp_path: Path, stripe_py: Path, openai_py: Path
) -> None:
    spec_id = (DEV / case_id / "spec_id").read_text(encoding="utf-8").strip()
    spec = load_spec(spec_id)
    repo = tmp_path / "repo"
    shutil.copytree(DEV / case_id / "repo", repo)
    plan = migrate(repo, spec)
    python = stripe_py if spec.sdk_package == "stripe" else openai_py
    result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=python)
    assert result.ok, [c for c in result.checks if not c.ok]
    assert result.uncovered_call_ids == []
    assert_accounted(plan, result)
    assert {c.call_id for c in result.checks} >= set(plan.call_ids)


def test_global_api_key_site_gets_a_real_constructor_check(tmp_path: Path, openai_py: Path) -> None:
    spec = load_spec(OPENAI_V1)
    repo = tmp_path / "repo"
    shutil.copytree(DEV / "O03" / "repo", repo)
    plan = migrate(repo, spec)
    api_key_ids = [e.call_id for e in plan.call_site_evidence if e.symbol_path == "openai.api_key"]
    assert len(api_key_ids) == 1
    ok_result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    ctor_checks = [c for c in ok_result.checks if c.call_id == api_key_ids[0]]
    assert ctor_checks and all(c.ok for c in ctor_checks)
    assert any("OpenAI" in c.detail for c in ctor_checks)

    edit(repo, "worker.py", "OpenAI(api_key=", "OpenAI(bogus_option=1, api_key=")
    bad = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    assert not bad.ok
    assert api_key_ids[0] in bad.uncovered_call_ids


def test_api_key_site_left_unmigrated_fails(tmp_path: Path, openai_py: Path) -> None:
    spec = load_spec(OPENAI_V1)
    repo = tmp_path / "repo"
    shutil.copytree(DEV / "O03" / "repo", repo)
    plan = migrate(repo, spec)
    edit(
        repo,
        "worker.py",
        'client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])',
        "client = object()",
    )
    result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    assert not result.ok
    api_key_id = next(
        e.call_id for e in plan.call_site_evidence if e.symbol_path == "openai.api_key"
    )
    assert api_key_id in result.uncovered_call_ids


# ---------- Task 2: unrelated calls must not block or use up a planned ID ----------
def test_unrelated_stripe_call_in_same_file_does_not_block(tmp_path: Path, stripe_py: Path) -> None:
    source = (
        "import stripe\n\n\n"
        'def customer():\n    return stripe.Customer.create(email="a@example.com")\n\n\n'
        'def invoice():\n    return stripe.Invoice.create(customer="c", billing="send_invoice")\n'
    )
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": source})
    assert len(plan.call_ids) == 1
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert result.ok, [c for c in result.checks if not c.ok]
    assert result.uncovered_call_ids == []
    assert {c.call_id for c in result.checks} == set(plan.call_ids)
    assert all("Customer" not in c.detail for c in result.checks)


def test_unrelated_call_before_the_planned_one_does_not_take_its_id(
    tmp_path: Path, stripe_py: Path
) -> None:
    source = (
        "import stripe\n\n\n"
        'def customer():\n    return stripe.Customer.create(email="a@example.com")\n\n\n'
        'def invoice():\n    return stripe.Invoice.create(customer="c", billing="send_invoice")\n'
    )
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": source})
    edit(
        repo,
        "billing.py",
        'customer="c", collection_method="send_invoice"',
        'customer="c", tax_percent=8, collection_method="send_invoice"',
    )
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    assert result.uncovered_call_ids == plan.call_ids


# ---------- Task 4: a bad recording blocks, a good one covers nothing ----------
from patchwright.verify import l3_contract


def recording(body: dict) -> dict:
    return {"method": "POST", "url": "https://api.stripe.com/v1/invoices", "body": body}


def invoice_spec_with_schema() -> ChangeSpec:
    spec = load_spec(INVOICE)
    delta = spec.contract_schema_delta.model_copy(
        update={"request_body_schema": {"type": "object", "properties": {"customer": {"type": "string"}}}}
    )
    return spec.model_copy(update={"contract_schema_delta": delta})


def test_failed_recording_blocks() -> None:
    (check,) = l3_contract._validate_recorded_requests(
        [recording({"customer": 5})], invoice_spec_with_schema()
    )
    assert not check.ok
    assert not L3Result(checks=[check]).ok


def test_good_recording_does_not_cover_a_call_that_l3_cannot_check(
    tmp_path: Path, stripe_py: Path
) -> None:
    source = (
        "import stripe\n\n\ndef make(x):\n"
        '    return stripe.Invoice.create(billing="send_invoice", **x)\n'
    )
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": source})
    result = run_l3(
        spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py,
        recorded_requests=[recording({"customer": "x", "collection_method": "send_invoice"})],
    )  # fmt: skip
    (seen,) = [c for c in result.checks if c.method == "recorded_http"]
    assert seen.ok and seen.call_id == "recorded_http:0"
    assert not result.ok
    assert set(result.uncovered_call_ids) >= set(plan.call_ids)
