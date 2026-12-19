"""Deterministic state machine, pre-flight git guards, and run-artifact persistence."""

from __future__ import annotations

import json
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from patchwright.schemas import PipelineState

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REGISTRY_ERROR = 3
EXIT_DIRTY_TREE = 4


class PatchwrightError(Exception):
    """Base domain exception carrying an explicit CLI exit code."""

    exit_code: int = EXIT_ERROR

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


class RegistryIntegrityError(PatchwrightError):
    """Raised when a ChangeSpec bundle fails schema, hash, or signature checks."""

    exit_code: int = EXIT_REGISTRY_ERROR


class DirtyWorktreeError(PatchwrightError):
    """Raised when the target repository has uncommitted changes or detached HEAD."""

    exit_code: int = EXIT_DIRTY_TREE


class StateTransitionError(PatchwrightError):
    """Raised when code attempts a transition forbidden by the Section 4 state machine."""

    exit_code: int = EXIT_ERROR


ALLOWED_TRANSITIONS: dict[PipelineState, frozenset[PipelineState]] = {
    PipelineState.INIT: frozenset({
        PipelineState.CHANGESPEC_LOADED,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.CHANGESPEC_LOADED: frozenset({
        PipelineState.DIGEST_ISSUE,
        PipelineState.VERSION_SCOPED,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.VERSION_SCOPED: frozenset({
        PipelineState.SKIPPED_NOT_APPLICABLE,
        PipelineState.CALLSITES_DISCOVERED,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.CALLSITES_DISCOVERED: frozenset({
        PipelineState.SKIPPED_NOT_APPLICABLE,
        PipelineState.BLAST_RADIUS_EVALUATED,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.BLAST_RADIUS_EVALUATED: frozenset({
        PipelineState.GUIDED_ISSUE,
        PipelineState.PATCH_PLAN_BUILT,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.PATCH_PLAN_BUILT: frozenset({
        PipelineState.PATCH_APPLIED,
        PipelineState.GUIDED_ISSUE,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.PATCH_APPLIED: frozenset({
        PipelineState.VERIFY_L1,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.VERIFY_L1: frozenset({
        PipelineState.VERIFY_L2,
        PipelineState.REPAIR_LOOP,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.VERIFY_L2: frozenset({
        PipelineState.VERIFY_L3,
        PipelineState.REPAIR_LOOP,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.VERIFY_L3: frozenset({
        PipelineState.PR_OPENED,
        PipelineState.PR_DRAFT_OPENED,
        PipelineState.GUIDED_ISSUE,
        PipelineState.REPAIR_LOOP,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.REPAIR_LOOP: frozenset({
        PipelineState.PATCH_APPLIED,
        PipelineState.FAIL_CLOSED_ABORT,
    }),
    PipelineState.FAIL_CLOSED_ABORT: frozenset({
        PipelineState.GUIDED_ISSUE,
    }),
    PipelineState.DIGEST_ISSUE: frozenset(),
    PipelineState.SKIPPED_NOT_APPLICABLE: frozenset(),
    PipelineState.GUIDED_ISSUE: frozenset(),
    PipelineState.PR_OPENED: frozenset(),
    PipelineState.PR_DRAFT_OPENED: frozenset(),
}


def generate_run_id() -> str:
    """Create a sortable, collision-resistant run ID."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def ensure_clean_git_repo(repo_path: Path) -> tuple[str, str]:
    """
    Verify repo_path is a clean git working tree on an attached branch.

    Returns (head_sha, branch_name) or raises DirtyWorktreeError (exit code 4).
    """
    resolved = repo_path.resolve()
    if not resolved.exists():
        raise DirtyWorktreeError(f"Repository path does not exist: {resolved}")

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(resolved), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    inside = _git("rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise DirtyWorktreeError(f"Not a git repository: {resolved}")

    status = _git("status", "--porcelain")
    if status.returncode != 0:
        raise DirtyWorktreeError(f"git status failed: {status.stderr.strip()}")
    if status.stdout.strip():
        raise DirtyWorktreeError(
            "Working tree is dirty; commit or stash changes before running Patchwright."
        )

    branch_proc = _git("symbolic-ref", "--short", "-q", "HEAD")
    if branch_proc.returncode != 0:
        raise DirtyWorktreeError("Detached HEAD is not supported; check out a branch first.")

    sha_proc = _git("rev-parse", "HEAD")
    if sha_proc.returncode != 0:
        raise DirtyWorktreeError(
            "Repository has no commits yet (HEAD cannot be resolved)."
        )

    return sha_proc.stdout.strip(), branch_proc.stdout.strip()


class RunOrchestrator:
    """Manages state transitions and immutable JSONL/markdown run artifacts."""

    def __init__(self, runs_root: Path = Path("runs"), run_id: str | None = None) -> None:
        self.run_id = run_id or generate_run_id()
        self.run_dir = runs_root / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.state_log_path = self.run_dir / "state.jsonl"
        self.report_path = self.run_dir / "report.md"
        self.state = PipelineState.INIT
        self.repair_attempts = 0
        self._append_state_record(
            from_state=None,
            to_state=PipelineState.INIT,
            reason="run_initialized",
            metadata={},
        )

    def transition(
        self,
        to_state: PipelineState,
        *,
        reason: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> PipelineState:
        """
        Validate and persist a state transition before any downstream side effect.
        """
        allowed = ALLOWED_TRANSITIONS[self.state]
        if to_state not in allowed:
            raise StateTransitionError(
                f"Illegal transition {self.state.value} -> {to_state.value}"
            )
        if to_state == PipelineState.REPAIR_LOOP:
            self.repair_attempts += 1
            if self.repair_attempts > 3:
                raise StateTransitionError("Repair budget exceeded (max_retries=3)")

        prev = self.state
        self._append_state_record(
            from_state=prev,
            to_state=to_state,
            reason=reason,
            metadata=metadata or {},
        )
        self.state = to_state
        return self.state

    def write_artifact(self, filename: str, content: str | dict[str, Any] | list[Any]) -> Path:
        """Persist a JSON or text artifact inside runs/<run_id>/."""
        target = self.run_dir / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            target.write_text(content, encoding="utf-8")
        else:
            target.write_text(
                json.dumps(content, indent=2, sort_keys=True, default=str) + "\n",
                encoding="utf-8",
            )
        return target

    def abort_fail_closed(
        self,
        reason: str,
        *,
        details: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Transition cleanly to FAIL_CLOSED_ABORT (if not already there) and emit report.md."""
        if (
            self.state != PipelineState.FAIL_CLOSED_ABORT
            and PipelineState.FAIL_CLOSED_ABORT in ALLOWED_TRANSITIONS[self.state]
        ):
            self.transition(
                PipelineState.FAIL_CLOSED_ABORT,
                reason=reason,
                metadata=metadata,
            )
        self.emit_report(status="FAIL_CLOSED_ABORT", summary=reason, details=details)

    def emit_report(self, *, status: str, summary: str, details: str = "") -> Path:
        """Write runs/<run_id>/report.md summarizing outcome and artifacts."""
        lines = [
            f"# Patchwright Run Report (`{self.run_id}`)",
            "",
            f"- **Final State:** `{self.state.value}` ({status})",
            f"- **Summary:** {summary}",
            f"- **Repair Attempts:** {self.repair_attempts}",
            f"- **Generated At:** {datetime.now(UTC).isoformat()}",
        ]
        if details:
            lines.extend(["", "## Details", "", details])
        return self.write_artifact("report.md", "\n".join(lines) + "\n")

    def _append_state_record(
        self,
        *,
        from_state: PipelineState | None,
        to_state: PipelineState,
        reason: str,
        metadata: dict[str, Any],
    ) -> None:
        record = {
            "ts": datetime.now(UTC).isoformat(),
            "run_id": self.run_id,
            "from_state": from_state.value if from_state else None,
            "to_state": to_state.value,
            "reason": reason,
            "metadata": metadata,
        }
        with self.state_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
            fh.flush()
