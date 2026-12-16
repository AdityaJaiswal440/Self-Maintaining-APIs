"""Stage 1: Vendor API change detection."""

from backend.pipeline.models import ChangeRecord, ChangelogEntry


def detect_changes(entries: list[ChangelogEntry]) -> list[ChangeRecord]:
    """Extract structured ChangeRecord items from raw vendor changelog entries."""
    raise NotImplementedError("Implement Stage 1 changelog extraction.")
