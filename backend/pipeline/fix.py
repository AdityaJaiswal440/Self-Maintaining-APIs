"""Stage 3: Minimal patch generation."""

from backend.pipeline.models import CallSite, PatchPlan


def generate_patches(call_sites: list[CallSite]) -> list[PatchPlan]:
    """Generate targeted diffs for each affected call site."""
    raise NotImplementedError("Implement Stage 3 patch generator.")
