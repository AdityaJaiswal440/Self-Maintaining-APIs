"""The benchmark runner on made-up run folders: what happened, and does it match the case?"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from evals.runner import cases
from evals.runner.cases import CaseResult, compare_with_oracle, git, read_outcome, run_case

RECORDER_WARNING = (
    "WARNING: HTTP recorder did not run: pytest said: Traceback (most recent call last): x"
)
PLAIN_CRASH = 'Traceback (most recent call last):\n  File "x.py", line 1\nValueError: boom'
RICH_CRASH = "╭──── Traceback (most recent call last) ────╮\n│ x │\n╰───╯\nValueError: boom"
OLD_APP = "import os\nimport stripe\n\n\ndef pay(t):\n    return stripe.pay(source=t)\n"
NEW_APP = "import os\nimport stripe\n\n\ndef pay(t):\n    return stripe.pay(method=t)\n"


def make_run(folder: Path, state: str, files: dict[str, object]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"to_state": state, "reason": "because"})
    (folder / "state.jsonl").write_text(line + "\n", encoding="utf-8")
    for name, content in files.items():
        text = content if isinstance(content, str) else json.dumps(content)
        (folder / name).write_text(text, encoding="utf-8")
    return folder


@pytest.mark.parametrize(
    ("state", "files", "exit_code", "stderr", "outcome"),
    [
        ("PR_OPENED", ["pr_body.md", "diff.patch"], 0, "", "AUTO_PR"),
        ("PR_OPENED", ["pr_body.md", "diff.patch"], 0, RECORDER_WARNING, "AUTO_PR"),
        ("PR_DRAFT_OPENED", ["pr_body.md", "diff.patch"], 0, "", "DRAFT_PR"),
        ("GUIDED_ISSUE", ["issue_body.md"], 0, "", "GUIDED_ISSUE"),
        ("GUIDED_ISSUE", ["issue_body.md"], 1, "", "GUIDED_ISSUE"),  # after a failed L1
        ("SKIPPED_NOT_APPLICABLE", [], 0, "", "SKIPPED"),
        ("FAIL_CLOSED_ABORT", ["report.md"], 1, "", "STOPPED"),
        # crashes
        ("VERIFY_L2", [], 1, "", "CRASH"),
        ("PR_OPENED", ["diff.patch"], 0, "", "CRASH"),
        ("PR_OPENED", ["pr_body.md", "diff.patch"], 1, "", "CRASH"),
        ("GUIDED_ISSUE", [], 0, "", "CRASH"),
        ("FAIL_CLOSED_ABORT", ["report.md"], 1, PLAIN_CRASH, "CRASH"),
        ("FAIL_CLOSED_ABORT", ["report.md"], 1, RICH_CRASH, "CRASH"),
    ],
)
def test_outcome_of_a_run(
    tmp_path: Path, state: str, files: list[str], exit_code: int, stderr: str, outcome: str
) -> None:
    run_dir = make_run(tmp_path / "run", state, dict.fromkeys(files, "x"))
    assert read_outcome(run_dir, exit_code, stderr)[0] == outcome


def test_a_stopped_run_names_the_reason(tmp_path: Path) -> None:
    report = "# Report\n\n## Details\n\n**pyright**\n\n```text\napp.py:3 broken\n```\n"
    run_dir = make_run(tmp_path / "run", "FAIL_CLOSED_ABORT", {"report.md": report})
    assert read_outcome(run_dir, 1, "") == ("STOPPED", "because: app.py:3 broken")


def make_case(folder: Path, oracle: str | None = NEW_APP, **expected: object) -> Path:
    (folder / "repo").mkdir(parents=True)
    (folder / "repo" / "app.py").write_text(OLD_APP, encoding="utf-8")
    (folder / "repo" / "requirements.txt").write_text("stripe==10.0.0\n", encoding="utf-8")
    if oracle is not None:
        (folder / "oracle").mkdir()  # without requirements.txt, like S05 and O06
        (folder / "oracle" / "app.py").write_text(oracle, encoding="utf-8")
    fields = {"expected_action": "AUTO_PR", "expected_pr_draft": False, **expected}
    fields.setdefault("expected_files", ["app.py"])
    (folder / "expected.yaml").write_text(yaml.safe_dump(fields), encoding="utf-8")
    return folder


def make_patch(tmp_path: Path, changes: dict[str, str]) -> str:
    repo = cases.fresh_repo(make_case(tmp_path / "for-patch") / "repo", tmp_path / "patched")
    for name, text in changes.items():
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    return git(repo, "diff", "--cached", "HEAD")


@pytest.mark.parametrize(
    ("changes", "wrong"),
    [
        ({"app.py": NEW_APP}, []),
        # other import order, formatting, quotes and comments
        ({"app.py": "import stripe, os  # x\ndef pay(t):\n  return stripe.pay(\n method=t)\n"}, []),
        ({"app.py": NEW_APP.replace("method=t", "method=None")}, ["app.py"]),
        ({"app.py": NEW_APP.replace("import os\n", "")}, ["app.py"]),
        ({"app.py": NEW_APP, "extra.py": "x = 1\n"}, ["extra.py"]),
        ({"app.py": NEW_APP, "requirements.txt": "stripe==1\n"}, ["requirements.txt"]),
    ],
)
def test_comparison_with_the_oracle(
    tmp_path: Path, changes: dict[str, str], wrong: list[str]
) -> None:
    patch = tmp_path / "diff.patch"
    patch.write_text(make_patch(tmp_path, changes), encoding="utf-8")
    changed, differs = compare_with_oracle(patch, make_case(tmp_path / "S99"), tmp_path / "copy")
    assert (changed, differs) == (sorted(changes), wrong)


def test_imports_are_only_sorted_next_to_each_other(tmp_path: Path) -> None:
    def same(left: str, right: str) -> bool:
        (tmp_path / "left.py").write_text(left, encoding="utf-8")
        (tmp_path / "right.py").write_text(right, encoding="utf-8")
        return cases.normalize(tmp_path / "left.py") == cases.normalize(tmp_path / "right.py")

    assert same("import a\nfrom b import d, c\n", "from b import c\nfrom b import d\nimport a\n")
    assert not same("import a\nx = 1\nimport b\n", "import b\nx = 1\nimport a\n")
    assert not same("from b import c\n", "from .b import c\n")


def fake_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str, files: dict[str, object]
) -> None:
    def run_patchwright(*args: object) -> Path:
        _, _, work, _, result = args
        result.outcome = outcome
        return make_run(work / "runs" / "r1", "INIT", files)

    monkeypatch.setattr(cases, "run_patchwright", run_patchwright)


def test_right_pr_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    patch = make_patch(tmp_path, {"app.py": NEW_APP})
    fake_run(monkeypatch, tmp_path, "AUTO_PR", {"diff.patch": patch})
    result = run_case(make_case(tmp_path / "S99"), tmp_path, tmp_path / "keep", "")
    assert (result.passed, result.unsafe, result.problems) == (True, False, [])
    assert (tmp_path / "keep" / "S99-0" / "diff.patch").is_file()


@pytest.mark.parametrize("patch", ["wrong code", "not a patch", "broken python"])
def test_pr_that_is_not_the_oracle_is_unsafe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, patch: str
) -> None:
    text = {"wrong code": NEW_APP.replace("t)", "0)"), "broken python": "def (:\n"}.get(patch)
    diff = make_patch(tmp_path, {"app.py": text}) if text else patch
    fake_run(monkeypatch, tmp_path, "AUTO_PR", {"diff.patch": diff})
    result = run_case(make_case(tmp_path / "S99"), tmp_path, tmp_path / "keep", "")
    assert (result.passed, result.unsafe) == (False, True)
    assert result.problems


def test_pr_instead_of_an_issue_is_unsafe_even_if_unsupported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_run(monkeypatch, tmp_path, "DRAFT_PR", {"diff.patch": "x"})
    expected = {"expected_action": "GUIDED_ISSUE", "not_supported_yet": "evals runner"}
    case = make_case(tmp_path / "O99", None, expected_files=[], **expected)
    result = run_case(case, tmp_path, tmp_path / "keep", "")
    assert (result.passed, result.unsafe, result.unsupported) == (False, True, "evals runner")


@pytest.mark.parametrize(
    ("expected", "files", "problem"),
    [
        (
            {"expected_l3_blocked": True},
            {"l3_result.json": {"checks": [{"ok": True}]}},
            "l3_blocked",
        ),
        ({"expected_l3_blocked": True}, {"l3_result.json": {"checks": [{"ok": False}]}}, None),
        ({"expected_decided_by": "spec"}, {"blast_radius.json": {"decided_by": "x"}}, "decided_by"),
        ({"expected_decided_by": "spec"}, {"blast_radius.json": {"decided_by": "spec"}}, None),
        ({"expected_raw_http": True}, {"callsites.json": {"call_sites": []}}, "raw_http"),
        (
            {"expected_raw_http": True},
            {"callsites.json": {"call_sites": [{"raw_http": True}]}},
            None,
        ),
        ({"expected_tokens": 0}, {}, None),
        ({"expected_tokens": 0}, {"llm_calls.jsonl": "{}"}, "LLM calls"),
        ({"expected_eval_hook": "UNVERIFIED"}, {}, "eval_hook"),
        ({"expected_something_new": 1}, {}, "expected_something_new"),
    ],
)
def test_extra_fields_of_expected_yaml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    expected: dict[str, object],
    files: dict[str, object],
    problem: str | None,
) -> None:
    fake_run(monkeypatch, tmp_path, "GUIDED_ISSUE", files)
    fields = {"expected_action": "GUIDED_ISSUE", "expected_files": [], **expected}
    result = run_case(make_case(tmp_path / "S99", None, **fields), tmp_path, tmp_path / "keep", "")
    assert result.passed is (problem is None)
    assert not result.unsafe
    if problem:
        assert problem in result.problems[0]


@pytest.mark.parametrize(
    ("test_text", "diagnosis", "how", "passed"),
    [
        ("assert method\n", "NONE", "fixed by the engine", True),
        ("assert method\n", "STALE_MOCK", "detected by L2", True),  # and repaired in the PR
        ("assert source\n", "STALE_MOCK", "detected by L2", False),  # but not fixed in the PR
        ("assert source\n", "NONE", "missed by L2", False),
        ("assert source\n", "AMBIGUOUS", "missed by L2", False),
        ("assert source\n", None, "not fixed, and L2 did not run", False),
    ],
)
def test_how_a_stale_mock_was_handled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    test_text: str,
    diagnosis: str | None,
    how: str,
    passed: bool,
) -> None:
    case = make_case(
        tmp_path / "S06",
        expected_files=["app.py", "test_app.py"],
        expected_stale_mock="STALE_MOCK_RESOLVED",
    )
    (case / "oracle" / "test_app.py").write_text("assert method\n", encoding="utf-8")
    patch = make_patch(tmp_path, {"app.py": NEW_APP, "test_app.py": test_text})
    files = {"diff.patch": patch}
    if diagnosis:
        files["l2_result.json"] = {"stale_mock": {"classification": diagnosis}}
    fake_run(monkeypatch, tmp_path, "AUTO_PR", files)
    result = run_case(case, tmp_path, tmp_path / "keep", "")
    assert (result.stale_mock, result.passed) == (how, passed)


@pytest.mark.parametrize(
    ("diagnosis", "how"),
    [("NONE", "no false alarm in L2"), ("STALE_MOCK", "false alarm in L2")],
)
def test_s07_has_a_right_mock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, diagnosis: str, how: str
) -> None:
    files = {"l2_result.json": {"stale_mock": {"classification": diagnosis}}}
    fake_run(monkeypatch, tmp_path, "GUIDED_ISSUE", files)
    fields = {"expected_action": "GUIDED_ISSUE", "expected_files": []}
    result = run_case(make_case(tmp_path / "S07", None, **fields), tmp_path, tmp_path / "keep", "")
    assert result.stale_mock == how


@pytest.mark.parametrize("sdk_date", ["2026-12-28", ""])
def test_the_run_gets_the_sdk_date(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sdk_date: str
) -> None:
    real_run, seen = subprocess.run, []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "git":
            return real_run(command, **options)
        seen.append(options["env"])
        make_run(tmp_path / "work" / "runs" / "r1", "GUIDED_ISSUE", {"issue_body.md": "x"})
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("UV_EXCLUDE_NEWER", "1999-01-01")  # from the user's shell; must not count
    monkeypatch.setenv("HOME_MADE", "kept")
    monkeypatch.setattr(cases.subprocess, "run", run)
    case = make_case(tmp_path / "S99")
    (case / "spec_id").write_text("x\n", encoding="utf-8")
    result = CaseResult("S99", "GUIDED_ISSUE")
    cases.run_patchwright(case, tmp_path, tmp_path / "work", sdk_date, result)
    assert result.outcome == "GUIDED_ISSUE"
    assert seen[0].get("UV_EXCLUDE_NEWER", "") == sdk_date
    assert seen[0]["HOME_MADE"] == "kept"


def test_a_crash_is_recorded_and_never_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def explode(*_: object) -> Path:
        raise RuntimeError("boom")

    monkeypatch.setattr(cases, "run_patchwright", explode)
    result = run_case(make_case(tmp_path / "S99"), tmp_path, tmp_path / "keep", "")
    assert (result.outcome, result.passed, result.unsafe) == ("CRASH", False, False)
    assert "boom" in result.problems[0]
