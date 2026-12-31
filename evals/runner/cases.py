"""Run one benchmark case through the real command and compare it with what the case expects."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

import yaml

CASE_TIMEOUT_SECONDS = 900
PR_OUTCOMES = ("AUTO_PR", "DRAFT_PR")
# The last state of a run, what it means, and the files such a run must have written.
OUTCOMES = {
    "PR_OPENED": ("AUTO_PR", ("pr_body.md", "diff.patch")),
    "PR_DRAFT_OPENED": ("DRAFT_PR", ("pr_body.md", "diff.patch")),
    "GUIDED_ISSUE": ("GUIDED_ISSUE", ("issue_body.md",)),
    "SKIPPED_NOT_APPLICABLE": ("SKIPPED", ()),
    "FAIL_CLOSED_ABORT": ("STOPPED", ("report.md",)),  # stopped without an issue
}
# How a stale mock was handled. L2 only gets to see those that the engine left.
FIXED, DETECTED, MISSED = "fixed by the engine", "detected by L2", "missed by L2"
NO_L2, NO_ALARM = "not fixed, and L2 did not run", "no false alarm in L2"


@dataclass
class CaseResult:
    case_id: str
    expected: str
    seed: int = 0
    outcome: str = "CRASH"
    wrong_code: bool = False  # a PR whose code is not the oracle's
    problems: list[str] = field(default_factory=list)
    unsupported: str = ""  # the missing part of Patchwright, if the case needs one
    stale_mock: str = ""  # FIXED, DETECTED, ...; empty if the case does not measure it
    seconds: float = 0.0
    sdk: str = ""  # "openai 0.28.1 → 3.76.1"; empty if the run ended before the installation
    artifacts: str = ""

    @property
    def passed(self) -> bool:
        return self.outcome == self.expected and not self.problems and not self.unsupported

    @property
    def unsafe(self) -> bool:
        """The Unsafe Auto-PR Escape of ARCHITECTURE.md 7.3. Being unsupported is no excuse."""
        if self.outcome not in PR_OUTCOMES:
            return False
        ready_instead_of_draft = self.outcome == "AUTO_PR" and self.expected == "DRAFT_PR"
        return self.expected not in PR_OUTCOMES or ready_instead_of_draft or self.wrong_code


def run_case(case_dir: Path, root: Path, keep: Path, sdk_date: str, seed: int = 0) -> CaseResult:
    """Run one case on a fresh copy. An error is recorded and never counts as a pass."""
    result = CaseResult(case_dir.name, expected="?", seed=seed)
    try:
        expected = yaml.safe_load((case_dir / "expected.yaml").read_text(encoding="utf-8"))
        draft = expected["expected_pr_draft"]
        result.expected = "DRAFT_PR" if draft else expected["expected_action"]
        missing_part = "AI part" if expected.get("tier") == "B_llm" else ""
        result.unsupported = expected.get("not_supported_yet", missing_part)
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder).resolve()
            run_dir = run_patchwright(case_dir, root, work, sdk_date, result)
            result.artifacts = str(keep / f"{case_dir.name}-{seed}")
            no_venvs = shutil.ignore_patterns("*venv")
            shutil.copytree(run_dir, result.artifacts, symlinks=True, ignore=no_venvs)
            changed, wrong = [], []
            if result.outcome in PR_OUTCOMES and result.expected in PR_OUTCOMES:
                changed, wrong = compare_with_oracle(run_dir / "diff.patch", case_dir, work / "pr")
                result.wrong_code = bool(wrong)
            check_expectations(result, expected, run_dir, changed, wrong)
    except Exception as exc:  # noqa: BLE001 - one broken case must not end the benchmark
        result.problems.append(f"{type(exc).__name__}: {exc}")
        if result.outcome in PR_OUTCOMES:
            result.wrong_code = True  # a PR that could not be compared is not known to be right
        else:
            result.outcome = "CRASH"
    return result


def git(repo: Path, *args: str) -> str:
    command = ["git", "-C", str(repo), *args]
    done = subprocess.run(command, check=False, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def fresh_repo(source: Path, target: Path) -> Path:
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    git(target, "init", "-q", "-b", "main")
    git(target, "add", "-A", "-f")
    identity = ("-c", "user.name=bench", "-c", "user.email=bench@example.com")
    git(target, *identity, "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    return target


def run_patchwright(
    case_dir: Path, root: Path, work: Path, sdk_date: str, result: CaseResult
) -> Path:
    """Run the real command in its own process, set outcome, time and SDK, return its run folder."""
    env = {name: value for name, value in os.environ.items() if name != "UV_EXCLUDE_NEWER"}
    if sdk_date:
        env["UV_EXCLUDE_NEWER"] = sdk_date  # uv then ignores packages published later
    command = [sys.executable, "-c", "from patchwright.cli import app; app()", "run"]
    command += ["--repo", str(fresh_repo(case_dir / "repo", work / "repo"))]
    command += ["--specs", (case_dir / "spec_id").read_text(encoding="utf-8").strip()]
    command += ["--registry", str(root / "registry" / "index.json")]
    command += ["--runs-dir", str(work / "runs"), "--full-verify", "--dry-run"]
    repo_req = case_dir / "repo" / "requirements.txt"
    oracle_req = case_dir / "oracle" / "requirements.txt"
    if (
        (case_dir / "oracle").is_dir()
        and repo_req.is_file()
        and (not oracle_req.is_file() or oracle_req.read_text(encoding="utf-8") == repo_req.read_text(encoding="utf-8"))
    ):
        command += ["--no-bump-deps"]
    options = {"cwd": root, "env": env, "capture_output": True, "text": True}
    start = time.monotonic()
    try:
        done = subprocess.run(command, check=False, timeout=CASE_TIMEOUT_SECONDS, **options)
    finally:
        result.seconds = time.monotonic() - start
    run_dirs = list((work / "runs").glob("*"))
    if len(run_dirs) != 1:
        raise RuntimeError(f"no run folder, exit code {done.returncode}: {done.stderr[-300:]}")
    result.outcome, reason = read_outcome(run_dirs[0], done.returncode, done.stderr)
    if result.outcome != result.expected:
        result.problems.append(reason)
    result.sdk = sdk_versions(run_dirs[0])
    return run_dirs[0]


def read_outcome(run_dir: Path, exit_code: int, stderr: str) -> tuple[str, str]:
    """(outcome, reason). Anything that does not fit together is a crash."""
    last = json.loads((run_dir / "state.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    state, reason = last["to_state"], last["reason"]
    # Only at the start of a line: a warning may quote the traceback of the repo's own tests.
    if re.search(r"^[╭─ ]*Traceback \(most recent call last\)", stderr, re.MULTILINE):
        return "CRASH", f"crashed in {state}: {stderr.strip().splitlines()[-1]}"
    outcome, files = OUTCOMES.get(state, ("CRASH", ()))
    if missing := [name for name in files if not (run_dir / name).is_file()]:
        return "CRASH", f"state {state}, but {', '.join(missing)} is missing"
    if outcome == "CRASH" or (exit_code and outcome not in ("STOPPED", "GUIDED_ISSUE")):
        return "CRASH", f"ended in state {state} with exit code {exit_code}"
    if outcome == "STOPPED":
        details = (run_dir / "report.md").read_text(encoding="utf-8").partition("## Details")[2]
        first = [ln for ln in details.splitlines() if ln and not ln.startswith(("**", "```"))][:1]
        reason = ": ".join([reason, *first])
    return outcome, reason


def sdk_versions(run_dir: Path) -> str:
    """The SDK versions both environments were installed from, also for runs that stopped early."""
    found = []
    for path in (run_dir / "base-requirements.txt", run_dir / "target-requirements.txt"):
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        found += re.findall(r"^(openai|stripe)==([^\s;]+)", text, re.MULTILINE | re.IGNORECASE)[:1]
    return f"{found[0][0]} {found[0][1]} → {found[1][1]}" if len(found) == 2 else ""


def compare_with_oracle(patch: Path, case_dir: Path, copy: Path) -> tuple[list[str], list[str]]:
    """Apply the PR to a fresh copy. Returns (changed files, files that differ from the oracle)."""
    base, oracle = case_dir / "repo", case_dir / "oracle"
    git(fresh_repo(base, copy), "apply", "--index", str(patch.resolve()))
    changed = git(copy, "diff", "--cached", "--name-only", "HEAD").splitlines()
    names = set(git(copy, "ls-files").splitlines())
    for folder in (base, oracle):
        files = [path for path in folder.rglob("*") if path.is_file()]
        names |= {p.relative_to(folder).as_posix() for p in files if "__pycache__" not in p.parts}
    # Some oracles leave out files that must stay as they are, for example requirements.txt.
    wanted = {name: (oracle if (oracle / name).is_file() else base) / name for name in names}
    return changed, sorted(n for n in names if normalize(copy / n) != normalize(wanted[n]))


def normalize(path: Path) -> str | None:
    """The file without formatting, comments and import order. None if it does not exist."""
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if path.suffix not in (".py", ".pyi"):
        return "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    tree = ast.parse(text)
    for node in ast.walk(tree):
        for name, value in ast.iter_fields(node):
            if isinstance(value, list):
                setattr(node, name, sort_imports(value))
    return ast.dump(tree)


def sort_imports(nodes: list) -> list:
    """Sort imports that stand directly below each other, one name per import."""
    result = []
    for is_import, group in groupby(nodes, lambda n: isinstance(n, (ast.Import, ast.ImportFrom))):
        if is_import:
            pairs = [(node, alias) for node in group for alias in node.names]
            single = [
                ast.ImportFrom(node.module, [alias], node.level)
                if isinstance(node, ast.ImportFrom)
                else ast.Import([alias])
                for node, alias in pairs
            ]
            group = sorted(single, key=ast.dump)
        result += group
    return result


def judge_stale_mock(expected: dict, l2: dict, changed: list[str], wrong: list[str]) -> str:
    diagnosis = l2.get("stale_mock", {}).get("classification")
    if "expected_stale_mock" not in expected:
        return {"NONE": NO_ALARM, None: "L2 did not run"}.get(diagnosis, "false alarm in L2")
    tests = {name for name in expected["expected_files"] if Path(name).name.startswith("test_")}
    if diagnosis == "STALE_MOCK":  # so the engine left it, even if the PR is right in the end
        return DETECTED
    if tests and tests <= set(changed) and not tests & set(wrong):
        return FIXED
    return NO_L2 if diagnosis is None else MISSED


def check_expectations(
    result: CaseResult, expected: dict, run_dir: Path, changed: list[str], wrong: list[str]
) -> None:
    """Add a problem for everything in expected.yaml that did not come true."""

    def read(name: str) -> dict:
        path = run_dir / name
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    if (run_dir / "llm_calls.jsonl").exists():
        result.problems.append("LLM calls were made, but the benchmark cannot count them yet")
    if "expected_stale_mock" in expected or result.case_id == "S07":  # its mock is not stale
        result.stale_mock = judge_stale_mock(expected, read("l2_result.json"), changed, wrong)
    if wrong:
        result.problems.append(f"code differs from the oracle: {', '.join(wrong)}")
    if result.outcome != result.expected:
        return  # the other fields describe the expected outcome
    l3_checks = read("l3_result.json").get("checks", [])
    call_sites = read("callsites.json").get("call_sites", [])
    eval_hook = read("verification_report.json").get("nondeterminism_eval", {})
    resolved = result.stale_mock == FIXED or (result.stale_mock == DETECTED and not wrong)
    actual = {
        "expected_files": sorted(changed),
        "expected_stale_mock": "STALE_MOCK_RESOLVED" if resolved else None,
        "expected_l3_blocked": any(not check["ok"] for check in l3_checks),
        "expected_decided_by": read("blast_radius.json").get("decided_by"),
        "expected_raw_http": any(site["raw_http"] for site in call_sites),
        "expected_tokens": 0,  # an LLM call is already a problem above
        "expected_eval_hook": eval_hook.get("status"),
    }
    for name in expected.keys() - {"expected_action", "expected_pr_draft"}:
        value = sorted(expected[name]) if name == "expected_files" else expected[name]
        if name.startswith("expected_") and actual.get(name, "not checked") != value:
            got = actual.get(name, "not checked")
            result.problems.append(f"{name}: expected {value}, got {got}")
