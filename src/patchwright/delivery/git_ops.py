"""Git worktree isolation, patch application, split commits, and idempotency hashing."""

from __future__ import annotations

import fcntl
import hashlib
import json
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from patchwright.orchestrator import PatchwrightError, ensure_clean_git_repo
from patchwright.patch.diff_utils import split_lines_keepends
from patchwright.schemas import ChangeSpec, PatchPlan, PatchRole

BOT_NAME = "patchwright[bot]"
BOT_EMAIL = "patchwright[bot]@users.noreply.github.com"


class GitDeliveryError(PatchwrightError):
    """Raised when git worktree, apply, or commit fails."""


def branch_name_for_spec(spec: ChangeSpec) -> str:
    """Return the fixed branch name per ARCHITECTURE.md Section 0."""
    return f"self-maintain/{spec.vendor.value}/{spec.spec_id}"


def compute_idempotency_key(
    *,
    repo_sha: str,
    spec: ChangeSpec,
    config: dict[str, Any] | None = None,
) -> str:
    """Deterministic 12-char idempotency key over (repo_sha, spec_sha, config_hash)."""
    spec_token = spec.bundle_sha256 or spec.spec_id
    cfg_json = json.dumps(config or {}, sort_keys=True, separators=(",", ":"))
    cfg_hash = hashlib.sha256(cfg_json.encode("utf-8")).hexdigest()
    combined = f"{repo_sha}|{spec_token}|{cfg_hash}".encode()
    return hashlib.sha256(combined).hexdigest()[:12]


def _run_git(cwd: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_text.encode("utf-8") if input_text is not None else None,
        capture_output=True,
        check=False,
    )
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


@contextmanager
def worktree_session(
    repo_root: Path,
    spec: ChangeSpec,
    *,
    keep_worktree: bool = False,
) -> Iterator[tuple[Path, str, str]]:
    """
    Create an isolated git worktree on `self-maintain/<vendor>/<spec-id>` at base HEAD.

    Never mutates the caller's checked-out branch. Yields (worktree_path, base_sha, branch_name).
    """
    root = repo_root.resolve()
    base_sha, _orig_branch = ensure_clean_git_repo(root)
    branch = branch_name_for_spec(spec)
    wt_root = root / ".patchwright" / "wt"
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / spec.spec_id
    lock_path = wt_root / f"{spec.spec_id}.lock"
    lock_fh = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock_fh.close()
        raise GitDeliveryError(
            f"Another patchwright run is already using worktree {wt_path}"
        ) from exc

    try:
        if wt_path.exists():
            _run_git(root, "worktree", "remove", "--force", str(wt_path))
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            _run_git(root, "worktree", "prune")

        proc = _run_git(root, "worktree", "add", "-B", branch, str(wt_path), base_sha)
        if proc.returncode != 0:
            raise GitDeliveryError(f"git worktree add failed: {proc.stderr.strip()}")

        try:
            yield wt_path, base_sha, branch
        finally:
            if not keep_worktree:
                rm_proc = _run_git(root, "worktree", "remove", "--force", str(wt_path))
                if rm_proc.returncode != 0 and wt_path.exists():
                    shutil.rmtree(wt_path, ignore_errors=True)
                _run_git(root, "worktree", "prune")
    finally:
        lock_path.unlink(missing_ok=True)
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()


def _validate_rel_path(worktree: Path, rel_file: str) -> Path:
    p = Path(rel_file)
    if p.is_absolute() or ".." in p.parts or rel_file.startswith("-"):
        raise GitDeliveryError(f"Unsafe relative path in PatchPlan: {rel_file!r}")
    target = (worktree / p).resolve()
    if not target.is_relative_to(worktree.resolve()):
        raise GitDeliveryError(f"Path escapes worktree: {rel_file!r}")
    return target


def apply_patch_plan(worktree: Path, plan: PatchPlan) -> list[str]:
    """
    Apply all FilePatch hunks and structured edits inside worktree atomically.

    Returns sorted list of modified relative file paths.
    """
    modified: set[str] = set()
    for patch in plan.patches:
        _validate_rel_path(worktree, patch.file)
        if patch.hunks:
            full_diff = "".join(patch.hunks)
            chk = _run_git(worktree, "apply", "--check", "-", input_text=full_diff)
            if chk.returncode != 0:
                raise GitDeliveryError(
                    f"Unified diff check failed for {patch.file}: {chk.stderr.strip()}"
                )
            app = _run_git(worktree, "apply", "-", input_text=full_diff)
            if app.returncode != 0:
                raise GitDeliveryError(
                    f"Unified diff apply failed for {patch.file}: {app.stderr.strip()}"
                )
            modified.add(patch.file)
        elif patch.edits:
            target = _validate_rel_path(worktree, patch.file)
            if not target.is_file():
                raise GitDeliveryError(f"Target file does not exist for structured edit: {patch.file}")
            lines = split_lines_keepends(target.read_bytes().decode("utf-8"))
            # Apply bottom-up to preserve line numbers across multiple edits in one file
            for edit in sorted(patch.edits, key=lambda e: e.start_line, reverse=True):
                if edit.end_line > len(lines):
                    raise GitDeliveryError(
                        f"Edit range {edit.start_line}..{edit.end_line} out of bounds for {patch.file}"
                    )
                slice_bytes = "".join(lines[edit.start_line - 1 : edit.end_line]).encode("utf-8")
                actual_sha = hashlib.sha256(slice_bytes).hexdigest()
                if actual_sha != edit.old_text_sha256:
                    raise GitDeliveryError(
                        f"old_text_sha256 mismatch at {patch.file}:{edit.start_line}..{edit.end_line}"
                    )
                replacement = edit.new_text
                if replacement and not replacement.endswith("\n"):
                    replacement += "\n"
                lines[edit.start_line - 1 : edit.end_line] = replacement.splitlines(keepends=True)
            target.write_bytes("".join(lines).encode("utf-8"))
            modified.add(patch.file)
    return sorted(modified)


def commit_patch_plan(worktree: Path, plan: PatchPlan) -> list[str]:
    """
    Create split commits inside worktree: one for call-site/code patches, one for paired test mocks.
    """
    code_files = sorted({p.file for p in plan.patches if p.role != PatchRole.TEST_MOCK})
    test_files = sorted({p.file for p in plan.patches if p.role == PatchRole.TEST_MOCK})

    commits: list[str] = []
    groups: list[tuple[list[str], str]] = []
    if code_files:
        groups.append((code_files, f"fix(api): apply {plan.spec_id} migration"))
    if test_files:
        groups.append((test_files, f"test(api): sync paired test mocks for {plan.spec_id}"))

    for files, msg in groups:
        add_proc = _run_git(worktree, "add", "--", *files)
        if add_proc.returncode != 0:
            raise GitDeliveryError(f"git add failed: {add_proc.stderr.strip()}")
        # Check if staged changes exist
        diff_proc = _run_git(worktree, "diff", "--cached", "--quiet")
        if diff_proc.returncode == 0:
            continue
        commit_proc = subprocess.run(
            [
                "git",
                "-C",
                str(worktree),
                "-c",
                f"user.name={BOT_NAME}",
                "-c",
                f"user.email={BOT_EMAIL}",
                "commit",
                "-m",
                msg,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if commit_proc.returncode != 0:
            raise GitDeliveryError(f"git commit failed: {commit_proc.stderr.strip()}")
        sha_proc = _run_git(worktree, "rev-parse", "HEAD")
        commits.append(sha_proc.stdout.strip())
    return commits


def worktree_diff(worktree: Path, base_sha: str) -> str:
    """Return full git diff between base_sha and worktree HEAD (plus unstaged if uncommitted)."""
    proc = _run_git(worktree, "diff", base_sha)
    if proc.returncode != 0:
        return ""
    return proc.stdout
