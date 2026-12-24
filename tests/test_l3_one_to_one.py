"""L3 matches planned calls to patched calls one to one, by position, and never by searching the file."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.schemas import PatchPlan
from patchwright.verify.l3_contract import L3Result, run_l3
from patchwright.verify.l3_sites import Occurrence, PlannedSite, build_line_map, match_sites
from tests.test_l3_hardening import (
    INVOICE,
    assert_accounted,
    edit,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401  (fixture)
    stripe_py,  # noqa: F401  (fixture)
)

OLD = 'stripe.Invoice.create(customer="{}", billing="send_invoice")'
NEW = 'stripe.Invoice.create(customer="{}", collection_method="send_invoice")'


def check(tmp_path: Path, python: Path, body: str, *edits: tuple[str, str]) -> L3Result:
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": f"import stripe\n\n\n{body}"})
    for old, new in edits:
        edit(repo, "billing.py", old, new)
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=python)
    assert_accounted(plan, result)
    return result


def without_patches(plan: PatchPlan) -> PatchPlan:
    return plan.model_copy(update={"patches": []})


SEPARATE = (
    f"def one():\n    return {OLD.format('a')}\n\n\n"
    + "".join(f"X{i} = {i}\n" for i in range(12))
    + f"\n\ndef other():\n    return {NEW.format('z')}\n"
)


def test_good_call_elsewhere_does_not_stand_in_when_positions_are_lost(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    lost = (NEW.format("a"), "None")
    result = check(tmp_path, stripe_py, SEPARATE, lost, ("def one():\n", "def one():  # note\n"))
    assert not result.ok


def test_plan_without_a_diff_for_the_file_is_uncovered(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    repo, plan = migrated_repo(
        tmp_path, INVOICE, {"billing.py": f"import stripe\n\nA = {OLD.format('a')}\n"}
    )
    result = run_l3(
        spec=load_spec(INVOICE),
        plan=without_patches(plan),
        patched_repo=repo,
        target_python=stripe_py,
    )
    assert result.uncovered_call_ids == plan.call_ids


@pytest.mark.parametrize("separator", [", ", ",\n        "])
def test_valid_unplanned_neighbour_does_not_stand_in_for_a_lost_planned_call(
    separator: str,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    body = f"def m():\n    return [{OLD.format('a')}{separator}{NEW.format('b')}]\n"
    result = check(tmp_path, stripe_py, body, (NEW.format("a"), "None"))
    assert len(result.uncovered_call_ids) == 1


@pytest.mark.parametrize("order", ["old first", "new first"])
def test_valid_unplanned_neighbour_on_the_same_line_still_passes(
    order: str,
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    calls = [OLD.format("a"), NEW.format("b")]
    if order == "new first":
        calls.reverse()
    result = check(tmp_path, stripe_py, f"def m():\n    return [{', '.join(calls)}]\n")
    assert result.ok, result.checks
    assert len([c for c in result.checks if c.method == "sdk_signature"]) == 1


def test_each_of_two_calls_on_one_line_is_checked_once_under_its_own_id(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    body = f"def m():\n    return [{OLD.format('a')}, {OLD.format('b')}]\n"
    result = check(
        tmp_path, stripe_py, body, ('customer="b", collection', 'customer="b", bogus=1, collection')
    )
    assert len(result.uncovered_call_ids) == 1
    signature_ids = [c.call_id for c in result.checks if c.method == "sdk_signature"]
    assert len(signature_ids) == len(set(signature_ids)) == 2


def test_extra_call_added_next_to_the_planned_one_is_unclear(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    body = f"def m():\n    return [{OLD.format('a')}]\n"
    result = check(
        tmp_path, stripe_py, body, (NEW.format("a"), f"{NEW.format('a')}, {NEW.format('q')}")
    )
    assert not result.ok


def test_drift_that_fits_two_places_is_unclear(tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    source = f"import stripe\n\n\ndef one():\n    return {OLD.format('a')}\n"
    repo, plan = migrated_repo(tmp_path, INVOICE, {"billing.py": source})
    path = repo / "billing.py"
    text = path.read_text(encoding="utf-8")
    path.write_text("# moved\n" + text + "\n\n" + text, encoding="utf-8")
    result = run_l3(spec=load_spec(INVOICE), plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok


def test_blank_lines_moved_by_a_formatter_do_not_lose_the_position(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    body = f"def m():\n    x = 1\n    return {OLD.format('a')}\n"
    assert check(tmp_path, stripe_py, body, ("    x = 1\n", "\n    x = 1\n\n")).ok


def test_positions_are_right_when_the_diff_has_several_hunks(
    tmp_path: Path,
    stripe_py: Path,  # noqa: F811
) -> None:
    filler = "".join(f"X{i} = {i}\n" for i in range(12))
    body = f"def one():\n    return {OLD.format('a')}\n\n\n{filler}\n\ndef two():\n    return {OLD.format('b')}\n"
    bad = ('customer="b", collection', 'customer="b", bogus=1, collection')
    result = check(tmp_path, stripe_py, body, ("import stripe\n", "# moved\nimport stripe\n"), bad)
    failing = [c for c in result.checks if not c.ok]
    assert result.uncovered_call_ids == [failing[0].call_id]
    assert any(c.ok and c.call_id != failing[0].call_id for c in result.checks)


def test_two_sites_cannot_share_the_only_call_that_fits_them() -> None:
    """Three sites and three calls, but the first two sites both need the same call."""

    def site(call_id: str, col: int, symbols: str) -> PlannedSite:
        return PlannedSite(call_id, "f.py", 1, col, 1, col + 1, lambda occ: occ.symbol in symbols)

    line_map = build_line_map(["@@ -1 +1 @@\n-old\n+new\n"], "new\n")
    assert line_map is not None
    found = [Occurrence("f.py", 1, col, "call", name, {}) for col, name in enumerate("XYZ")]
    sites = [site("1", 0, "X"), site("2", 1, "X"), site("3", 2, "XYZ")]
    matched, unmatched = match_sites(sites, {}, {"f.py": found}, {"f.py": line_map})
    assert matched == {} and set(unmatched) == {"1", "2", "3"}
