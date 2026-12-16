"""Stage 2: Codebase impact analysis."""

from pathlib import Path
from backend.pipeline.models import CallSite, ChangeRecord


def scan_codebase(repo_root: Path, changes: list[ChangeRecord]) -> list[CallSite]:
    """Scan Python files under repo_root and match call sites to actionable changes."""
    raise NotImplementedError("Implement Stage 2 AST codebase scanner.")
