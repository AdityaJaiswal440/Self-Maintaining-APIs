"""`patchwright bench run`: run every case of a suite, one after the other, and save the scores."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from evals.runner.cases import git, run_case
from evals.runner.scores import (
    NAMES,
    append_to_history,
    compute_scores,
    render_table,
    save_to_ledger,
)

from patchwright.orchestrator import generate_run_id
from patchwright.verify.docker_sandbox import SandboxError, find_image

# Newer SDKs can change the results. Move this date on purpose, in its own commit.
SDK_DATE = "2026-12-28"


class BenchError(Exception):
    """The benchmark cannot start, so there is nothing to score."""


def run_suite(root: Path, suite: str, seeds: int, newest_sdks: bool = False) -> bool:
    """Run the suite and save the results. Returns True if no case ended in an unsafe PR."""
    try:
        image = find_image()
    except (SandboxError, OSError) as exc:
        raise BenchError(f"The benchmark needs Docker and the sandbox image. {exc}") from exc
    # The results of the last run are not a change to the code under test.
    changes = git(root, "status", "--porcelain", "--", ".", ":(exclude)evals/results")
    info = {
        "run_id": generate_run_id(),
        "date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "suite": suite,
        "git_commit": git(root, "rev-parse", "HEAD").strip(),
        "dirty": bool(changes.strip()),
        "sandbox_image": image.image_id,
        "sdk_date": "" if newest_sdks else SDK_DATE,
    }
    results, keep_in = [], root / "runs" / "bench" / info["run_id"]
    for expected in sorted((root / "evals" / "fixtures" / suite).glob("*/expected.yaml")):
        for seed in range(seeds):
            r = run_case(expected.parent, root, keep_in, info["sdk_date"], seed)
            results.append(r)
            verdict = "UNSAFE" if r.unsafe else "passed" if r.passed else "not passed"
            print(f"{r.case_id}: {NAMES[r.outcome]}, {verdict}", flush=True)
    if not results:
        raise BenchError(f"No benchmark cases found for suite {suite!r}")
    scores = compute_scores(results)
    table = render_table(info, scores, results)
    results_dir = root / "evals" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / f"{suite}.md").write_text(table, encoding="utf-8")
    append_to_history(results_dir / "history.jsonl", info, scores, results)
    save_to_ledger(root / "eval_ledger.sqlite", info, scores, results)
    print(f"\n{table}")
    return scores["unsafe"] == 0
