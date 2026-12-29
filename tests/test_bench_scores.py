"""Scores, ledger, table and exit code of the benchmark, computed from made-up results."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from evals.runner import bench
from evals.runner.cases import DETECTED, FIXED, MISSED, NO_ALARM, NO_L2, CaseResult
from evals.runner.scores import (
    append_to_history,
    compute_scores,
    render_table,
    save_to_ledger,
    wilson,
)
from typer.testing import CliRunner

from patchwright.cli import app
from patchwright.verify.docker_sandbox import SandboxError, SandboxImage

INFO = {
    "run_id": "r1",
    "date": "2026-01-02 03:04 UTC",
    "suite": "dev",
    "git_commit": "abc123",
    "dirty": False,
    "sandbox_image": "sha256:1",
    "sdk_date": "2026-01-01",
}
SDK = "openai 0.28.1 → 3.76.1"


def make(case_id: str, expected: str, outcome: str, seconds: float = 1.0, **more) -> CaseResult:
    return CaseResult(case_id, expected, outcome=outcome, seconds=seconds, **more)


def made_up_results() -> list[CaseResult]:
    return [
        make("A1", "AUTO_PR", "AUTO_PR", 4.0, sdk=SDK, stale_mock=FIXED),
        make("A2", "AUTO_PR", "AUTO_PR", 2.0, wrong_code=True, problems=["code differs"]),  # unsafe
        make("A3", "AUTO_PR", "STOPPED", 3.0, unsupported="AI part", stale_mock=DETECTED),
        make("A4", "AUTO_PR", "CRASH", 5.0, problems=["boom | bang"], stale_mock=NO_L2),
        make("D1", "DRAFT_PR", "DRAFT_PR", 1.0, stale_mock=MISSED),
        make("G1", "GUIDED_ISSUE", "GUIDED_ISSUE", 1.0, stale_mock=NO_ALARM),
        make("G2", "GUIDED_ISSUE", "DRAFT_PR", 1.0, unsupported="evals runner"),  # unsafe
        make("G3", "GUIDED_ISSUE", "SKIPPED", 1.0),
    ]


def test_scores() -> None:
    assert compute_scores(made_up_results()) == {
        "total": 8,
        "repeats": 1,
        "passed": 3,  # A1, D1, G1
        "prs_opened": 4,  # A1, A2, D1, G2
        "prs_right": 2,  # A1, D1
        "pr_cases": 5,
        "non_pr_cases": 3,
        "refused": 1,  # G1; G3 was skipped, but expects an issue
        "false_positives": 1,  # G2
        "unsafe": 2,  # A2, G2
        "mocks": 4,  # not G1, whose mock is right
        "mocks_fixed": 1,
        "mocks_in_l2": 2,  # A3, D1
        "mocks_detected": 1,
        "mean_seconds": 2.25,
        "p95_seconds": 5.0,
        "cost_usd": 0.0,
    }


@pytest.mark.parametrize(
    ("part", "whole", "repeats", "text"),
    [
        (16, 20, 1, "58.4% to 91.9%"),
        (0, 20, 1, "0.0% to 16.1%"),
        (20, 20, 1, "83.9% to 100.0%"),
        (48, 60, 3, "58.4% to 91.9%"),  # repeats of a case are not more cases
        (0, 0, 1, "-"),
    ],
)
def test_wilson_range(part: int, whole: int, repeats: int, text: str) -> None:
    assert wilson(part, whole, repeats) == text


def test_p95_is_the_19th_of_20() -> None:
    results = [make(f"C{n}", "AUTO_PR", "AUTO_PR", float(n)) for n in range(20, 0, -1)]
    assert compute_scores(results)["p95_seconds"] == 19.0


@pytest.mark.parametrize(
    ("expected", "outcome", "wrong_code", "unsafe"),
    [
        ("AUTO_PR", "AUTO_PR", False, False),
        ("AUTO_PR", "AUTO_PR", True, True),
        ("AUTO_PR", "DRAFT_PR", False, False),  # too careful, so not passed, but not unsafe
        ("AUTO_PR", "DRAFT_PR", True, True),
        ("DRAFT_PR", "DRAFT_PR", True, True),
        ("DRAFT_PR", "AUTO_PR", False, True),  # a ready PR where only a draft is allowed
        ("GUIDED_ISSUE", "AUTO_PR", False, True),
        ("GUIDED_ISSUE", "DRAFT_PR", False, True),  # a draft is no loophole
        ("SKIPPED", "DRAFT_PR", False, True),
        ("GUIDED_ISSUE", "STOPPED", False, False),
        ("AUTO_PR", "CRASH", False, False),
    ],
)
def test_unsafe_rule(expected: str, outcome: str, wrong_code: bool, unsafe: bool) -> None:
    result = make("X", expected, outcome, wrong_code=wrong_code)
    assert result.unsafe is unsafe
    assert not (result.unsafe and compute_scores([result])["unsafe"] == 0)


@pytest.mark.parametrize("more", [{"unsupported": "AI part"}, {"problems": ["files differ"]}])
def test_no_pass_with_a_problem_or_without_support(more: dict) -> None:
    assert make("X", "AUTO_PR", "AUTO_PR").passed
    assert not make("X", "AUTO_PR", "AUTO_PR", **more).passed


def test_table() -> None:
    results = made_up_results()
    table = render_table(INFO, compute_scores(results), results)
    assert "- **Date:** 2026-01-02 03:04 UTC" in table
    assert "- **Git commit:** `abc123`\n" in table
    assert f"- **SDK versions (before → after):** {SDK}\n" in table
    assert "| Pass@1 | 37.5% (3 of 8) | 13.7% to 69.4% |" in table
    assert "| Right PRs, out of all PRs opened | 50.0% (2 of 4) | 15.0% to 85.0% |" in table
    assert "| Fixed, out of all cases that expect a PR | 40.0% (2 of 5) | 11.8% to 76.9% |" in table
    assert (
        "| Refused, out of all cases that expect no PR | 33.3% (1 of 3) | 6.1% to 79.2% |" in table
    )
    assert "| False-Positive Rate | 33.3% (1 of 3) | |" in table
    assert "| Unsafe Auto-PR Escape Rate (must be 0%) | 25.0% (2 of 8) | 7.1% to 59.1% |" in table
    assert "| Stale mocks fixed by the engine | 25.0% (1 of 4) | |" in table
    assert "| Stale mocks detected by L2, if the engine left them | 50.0% (1 of 2) | |" in table
    assert (
        "| 3.0 s | - | not supported yet: the AI part is not built; stale mock: detected" in table
    )
    assert "| **UNSAFE**; not supported yet: the evals runner is not built |" in table
    assert "; boom / bang |" in table  # a pipe would break the table
    assert "Flaky" not in table
    assert "**dirty**" not in table
    assert "**dirty**" in render_table({**INFO, "dirty": True}, compute_scores(results), results)


def test_the_table_says_which_sdks_were_allowed() -> None:
    results = made_up_results()
    frozen = render_table(INFO, compute_scores(results), results)
    assert "- **SDKs:** frozen, only versions up to 2026-01-01\n" in frozen
    assert "NEWEST" not in frozen
    newest = render_table({**INFO, "sdk_date": ""}, compute_scores(results), results)
    assert newest.startswith("# Benchmark results: dev suite, NEWEST SDKs\n")
    assert "- **SDKs:** **newest, not frozen**. Do not compare with frozen runs" in newest


def test_note_on_an_unsupported_case_that_ends_safely() -> None:
    note = "safe, but not supported yet: the evals runner is not built"
    right = make("O09", "GUIDED_ISSUE", "GUIDED_ISSUE", unsupported="evals runner")
    table = render_table(INFO, compute_scores([right]), [right])
    assert f"| O09 | Guided Issue | Guided Issue | **no** | 1.0 s | - | {note} |" in table
    wrong = make("S05", "AUTO_PR", "AUTO_PR", unsupported="AI part", wrong_code=True)
    assert "safe, but" not in render_table(INFO, compute_scores([wrong]), [wrong])


def test_repeats_with_different_results_are_flaky() -> None:
    results = [make("A1", "AUTO_PR", "AUTO_PR"), make("A1", "AUTO_PR", "STOPPED", seed=1)]
    results += [make("A2", "AUTO_PR", "AUTO_PR"), make("A2", "AUTO_PR", "AUTO_PR", seed=1)]
    assert "**Flaky** (different results between repeats): A1\n" in render_table(
        INFO, compute_scores(results), results
    )


def test_ledger_keeps_every_run(tmp_path: Path) -> None:
    results = made_up_results()
    for run_id in ("r1", "r2"):
        info = {**INFO, "run_id": run_id, "dirty": run_id == "r2"}
        save_to_ledger(tmp_path / "l.sqlite", info, compute_scores(results), results)
    db = sqlite3.connect(tmp_path / "l.sqlite")
    runs = "SELECT run_id, date, git_commit, dirty, sdk_date, sdk_versions FROM bench_runs"
    row = (INFO["date"], "abc123")
    more = ("2026-01-01", SDK)
    assert db.execute(runs).fetchall() == [("r1", *row, 0, *more), ("r2", *row, 1, *more)]
    ((text,), _) = db.execute("SELECT scores FROM bench_runs").fetchall()
    assert json.loads(text) == compute_scores(results)
    unsafe = "SELECT case_id FROM bench_cases WHERE run_id = 'r2' AND unsafe ORDER BY case_id"
    assert db.execute(unsafe).fetchall() == [("A2",), ("G2",)]
    assert db.execute("SELECT count(*) FROM bench_cases").fetchone() == (16,)
    db.close()


def test_ledger_takes_new_scores_and_keeps_old_rows_readable(tmp_path: Path) -> None:
    path = tmp_path / "l.sqlite"
    db = sqlite3.connect(path)  # as the first version of the benchmark wrote it
    db.execute("CREATE TABLE bench_runs (run_id, date, passed, unsafe)")
    db.execute("INSERT INTO bench_runs VALUES ('old', 'then', 16, 1)")
    db.execute("CREATE TABLE bench_cases (run_id, case_id, outcome)")
    db.execute("INSERT INTO bench_cases VALUES ('old', 'O09', 'DRAFT_PR')")
    db.commit()
    results = made_up_results()
    for run_id, more in (("r1", {}), ("r2", {"brand_new": 7})):
        save_to_ledger(path, {**INFO, "run_id": run_id}, compute_scores(results) | more, results)
    old = "SELECT run_id, date, passed, unsafe, scores FROM bench_runs WHERE scores IS NULL"
    assert db.execute(old).fetchall() == [("old", "then", 16, 1, None)]
    old_case = "SELECT outcome FROM bench_cases WHERE run_id = 'old'"
    assert db.execute(old_case).fetchall() == [("DRAFT_PR",)]
    both = "SELECT coalesce(json_extract(scores, '$.passed'), passed) FROM bench_runs"
    assert db.execute(both).fetchall() == [(16,), (3,), (3,)]
    new = "SELECT json_extract(scores, '$.brand_new') FROM bench_runs WHERE run_id = 'r2'"
    assert db.execute(new).fetchone() == (7,)
    db.close()


def test_history_gets_one_line_per_run(tmp_path: Path) -> None:
    results = made_up_results()
    for run_id in ("r1", "r2"):
        info = {**INFO, "run_id": run_id}
        append_to_history(tmp_path / "h.jsonl", info, compute_scores(results), results)
    text = (tmp_path / "h.jsonl").read_text(encoding="utf-8")
    first, second = [json.loads(line) for line in text.splitlines()]
    assert (first["run_id"], second["run_id"]) == ("r1", "r2")
    assert first["scores"] == compute_scores(results)
    assert (first["git_commit"], first["sdk_date"]) == ("abc123", "2026-01-01")
    assert first["sdk_versions"] == SDK
    assert first["not_passed"] == ["A2", "A3", "A4", "G2", "G3"]


@pytest.fixture
def small_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git repo with two cases, and Docker replaced."""
    for case in ("A1", "A2"):
        folder = tmp_path / "evals" / "fixtures" / "dev" / case
        folder.mkdir(parents=True)
        (folder / "expected.yaml").write_text("x: 1\n", encoding="utf-8")
    (tmp_path / "evals" / "results").mkdir()
    (tmp_path / ".gitignore").write_text("eval_ledger.sqlite\n", encoding="utf-8")
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "."], [*identity, "commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    monkeypatch.setattr(bench, "find_image", lambda: SandboxImage("sha256:1", "3.11", "x"))
    return tmp_path


def test_suite_continues_after_a_crash_and_reports_unsafe(
    small_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = {"A1": "CRASH", "A2": "AUTO_PR"}
    wrong = True
    monkeypatch.setattr(
        bench,
        "run_case",
        lambda case, root, keep, sdk_date, seed: make(
            case.name, "AUTO_PR", outcomes[case.name], wrong_code=wrong, seed=seed
        ),
    )
    assert bench.run_suite(small_repo, "dev", 1) is False
    table = (small_repo / "evals" / "results" / "dev.md").read_text(encoding="utf-8")
    assert "| A1 | PR | crash | **no** |" in table
    assert "**UNSAFE**" in table
    assert "**dirty**" not in table

    wrong = False
    assert bench.run_suite(small_repo, "dev", 2) is True
    table = (small_repo / "evals" / "results" / "dev.md").read_text(encoding="utf-8")
    assert "(2 of 4)" in table
    assert "**dirty**" not in table  # dev.md and history.jsonl of the first run do not count
    history = (small_repo / "evals" / "results" / "history.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line)["dirty"] for line in history.splitlines()] == [False, False]

    (small_repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    bench.run_suite(small_repo, "dev", 1)
    table = (small_repo / "evals" / "results" / "dev.md").read_text(encoding="utf-8")
    assert "**dirty**" in table


@pytest.mark.parametrize(("newest", "allowed"), [(False, "2026-12-28"), (True, "")])
def test_sdks_are_frozen_unless_asked_otherwise(
    small_repo: Path, monkeypatch: pytest.MonkeyPatch, newest: bool, allowed: str
) -> None:
    seen = []

    def run_case(case: Path, root: Path, keep: Path, sdk_date: str, seed: int) -> CaseResult:
        seen.append(sdk_date)
        return make(case.name, "AUTO_PR", "AUTO_PR")

    monkeypatch.setattr(bench, "run_case", run_case)
    bench.run_suite(small_repo, "dev", 1, newest)
    assert seen == [allowed, allowed]
    line = (small_repo / "evals" / "results" / "history.jsonl").read_text(encoding="utf-8")
    assert json.loads(line)["sdk_date"] == allowed


@pytest.mark.parametrize(("safe", "exit_code"), [(True, 0), (False, 1)])
@pytest.mark.parametrize("options", [[], ["--newest-sdks"]])
def test_exit_code(
    monkeypatch: pytest.MonkeyPatch, safe: bool, exit_code: int, options: list[str]
) -> None:
    seen = []
    monkeypatch.setattr(bench, "run_suite", lambda *args: seen.append(args) or safe)
    arguments = ["bench", "run", "--suite", "dev", *options]
    assert CliRunner().invoke(app, arguments).exit_code == exit_code
    assert seen[0][1:] == ("dev", 1, bool(options))


@pytest.mark.parametrize("suite", ["holdout", "all"])
def test_only_the_dev_suite_runs(monkeypatch: pytest.MonkeyPatch, suite: str) -> None:
    monkeypatch.setattr(bench, "run_suite", lambda *_: pytest.fail("must not start"))
    assert CliRunner().invoke(app, ["bench", "run", "--suite", suite]).exit_code == 2


def test_no_run_without_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_docker() -> None:
        raise SandboxError("Docker is not available")

    monkeypatch.setattr(bench, "find_image", no_docker)
    monkeypatch.setattr(bench, "run_case", lambda *_: pytest.fail("must not start"))
    assert CliRunner().invoke(app, ["bench", "run"]).exit_code == 2


def test_empty_suite_fails_with_bench_error(
    small_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench, "run_case", lambda *_: pytest.fail("must not start"))
    with pytest.raises(bench.BenchError, match="No benchmark cases found"):
        bench.run_suite(small_repo, "holdout", 1)
