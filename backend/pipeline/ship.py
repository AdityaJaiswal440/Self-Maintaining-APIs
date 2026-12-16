"""Stage 4: Pull request automation."""

from backend.pipeline.models import PatchPlan, PullRequestResult


def open_pull_request(patch: PatchPlan, target_repo: str | None = None) -> PullRequestResult:
    """Create a branch, commit the patch, and open a pull request."""
    raise NotImplementedError("Implement Stage 4 PR automation.")
