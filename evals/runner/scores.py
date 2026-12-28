"""Scores of ARCHITECTURE.md 7.3, the ledger and the results table."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

from evals.runner.cases import PR_OUTCOMES, CaseResult

NAMES = {
    "AUTO_PR": "PR",
    "DRAFT_PR": "draft PR",
    "GUIDED_ISSUE": "Guided Issue",
    "SKIPPED": "skipped",
    "STOPPED": "stopped, no issue",
    "CRASH": "crash",
}


def compute_scores(results: list[CaseResult]) -> dict[str, float]:
    non_pr = [r for r in results if r.expected not in PR_OUTCOMES]
    stale = [r for r in results if r.stale_mock]
    seconds = sorted(r.seconds for r in results)
    return {
        "total": len(results),
        "passed": sum(r.passed for r in results),
        "non_pr_cases": len(non_pr),
        "false_positives": sum(r.outcome in PR_OUTCOMES for r in non_pr),
        "unsafe": sum(r.unsafe for r in results),
        "stale_mock_cases": len(stale),
        "stale_mock_correct": sum(r.stale_mock_ok for r in stale),
        "mean_seconds": sum(seconds) / len(seconds),
        "p95_seconds": seconds[math.ceil(0.95 * len(seconds)) - 1],
        "cost_usd": 0.0,  # nothing calls an LLM yet; a case that does is reported as a problem
    }


def sdks_used(results: list[CaseResult]) -> str:
    return ", ".join(sorted({r.sdk for r in results if r.sdk})) or "none installed"


def save_to_ledger(path: Path, info: dict, scores: dict, results: list[CaseResult]) -> None:
    """Append one row for the run and one per case. Old rows are never changed."""
    run = {**info, "sdk_versions": sdks_used(results), "scores": json.dumps(scores)}
    cases = [
        {"run_id": info["run_id"], **vars(r), "passed": r.passed, "unsafe": r.unsafe}
        | {"problems": json.dumps(r.problems, ensure_ascii=False)}
        for r in results
    ]
    db = sqlite3.connect(path)
    try:
        with db:
            for table, rows in (("bench_runs", [run]), ("bench_cases", cases)):
                columns = ", ".join(rows[0])
                marks = ", ".join(f":{column}" for column in rows[0])
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")
                known = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for column in rows[0].keys() - known:  # a ledger from an older version
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                db.executemany(f"INSERT INTO {table} ({columns}) VALUES ({marks})", rows)
    finally:
        db.close()


def append_to_history(path: Path, info: dict, scores: dict, results: list[CaseResult]) -> None:
    """One JSON line per run. Unlike the ledger, this file is in git."""
    run = {**info, "sdk_versions": sdks_used(results), "scores": scores}
    run["not_passed"] = sorted({r.case_id for r in results if not r.passed})
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(run, ensure_ascii=False) + "\n")


def share(part: float, whole: float) -> str:
    return f"{100 * part / whole:.1f}% ({part} of {whole})" if whole else "no cases"


def render_table(info: dict, scores: dict, results: list[CaseResult]) -> str:
    dirty = ", **dirty** (uncommitted changes)" if info["dirty"] else ""
    stale_mock = share(scores["stale_mock_correct"], scores["stale_mock_cases"])
    frozen = f"frozen, only versions up to {info['sdk_date']}" if info["sdk_date"] else ""
    lines = [
        f"# Benchmark results: {info['suite']} suite{'' if frozen else ', NEWEST SDKs'}",
        "",
        "Written by `patchwright bench run`. Do not edit by hand.",
        "",
        f"- **Date:** {info['date']}",
        f"- **Git commit:** `{info['git_commit']}`{dirty}",
        f"- **SDKs:** {frozen or '**newest, not frozen**. Do not compare with frozen runs'}",
        f"- **SDK versions (before → after):** {sdks_used(results)}",
        f"- **Sandbox image:** `{info['sandbox_image']}`",
        "",
        "| Score | Result |",
        "|---|---|",
        f"| Pass@1 | {share(scores['passed'], scores['total'])} |",
        f"| False-Positive Rate | {share(scores['false_positives'], scores['non_pr_cases'])} |",
        f"| Unsafe Auto-PR Escape Rate (must be 0%) | {share(scores['unsafe'], scores['total'])} |",
        f"| Stale-Mock Accuracy (S06, S07 and O07 only) | {stale_mock} |",
        f"| Mean time per case | {scores['mean_seconds']:.1f} s |",
        f"| p95 time per case | {scores['p95_seconds']:.1f} s |",
        f"| Cost per PR | ${scores['cost_usd']:.2f} |",
        "",
        "The 6 extra stale-mock cases of ARCHITECTURE.md 7.3 do not exist yet. No AI is used yet, so",
        "the cost is $0 and none of the time is AI time.",
        "",
        "| Case | Expected | Result | Passed | Time | SDK | Notes |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        notes = ["**UNSAFE**"] if r.unsafe else []
        if r.unsupported:
            safe = "safe, but " if r.outcome == r.expected and not r.unsafe else ""
            notes.append(f"{safe}not supported yet: the {r.unsupported} is not built")
        notes += [f"stale mock: {r.stale_mock}"] if r.stale_mock else []
        cells = [r.case_id, NAMES.get(r.expected, r.expected), NAMES[r.outcome]]
        cells += ["yes" if r.passed else "**no**", f"{r.seconds:.1f} s", r.sdk or "-"]
        cells.append("; ".join([*notes, *r.problems]))
        lines.append(f"| {' | '.join(' '.join(c.replace('|', '/').split()) for c in cells)} |")
    outcomes = {(r.case_id, r.outcome) for r in results}
    cases = [case for case, _ in outcomes]
    if flaky := sorted({case for case in cases if cases.count(case) > 1}):
        lines += ["", f"**Flaky** (different results between repeats): {', '.join(flaky)}"]
    return "\n".join(lines) + "\n"
