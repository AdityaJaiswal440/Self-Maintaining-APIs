"""Idempotent GitHub branch push and PR / Draft PR / Issue delivery via PyGithub (Section 6.7)."""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from github import Auth, Github, GithubException
from pydantic import BaseModel

from patchwright.delivery.git_ops import GitDeliveryError

_IDEM_KEY_RE = re.compile(r"<!--\s*patchwright:key=([A-Za-z0-9_-]+)\s*-->")
_HTTPS_REMOTE_RE = re.compile(r"^https?://[^/]+/([^/]+/[^/]+?)(?:\.git)?/?$")
_SSH_REMOTE_RE = re.compile(r"^(?:ssh://)?git@[^/:]+[:/]([^/]+/[^/]+?)(?:\.git)?/?$")


class DeliveryOutcome(BaseModel):
    """Structured audit record persisted to runs/<id>/delivery.json."""

    kind: Literal["pr", "guided_issue", "digest_issue"]
    action: Literal["created", "updated", "noop"]
    url: str
    number: int
    draft: bool = False
    branch: str | None = None
    idem_key: str
    spec_id: str


def extract_idem_key(body: str | None) -> str | None:
    """Extract hidden Patchwright idempotency key from a PR or Issue body."""
    if not body:
        return None
    m = _IDEM_KEY_RE.search(body)
    return m.group(1) if m else None


def parse_github_repo_slug(repo_root: Path, remote: str = "origin") -> str | None:
    """Infer `owner/repo` from GITHUB_REPOSITORY or `git remote get-url <remote>`."""
    env_slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_slug and "/" in env_slug:
        return env_slug

    proc = subprocess.run(
        ["git", "-C", str(repo_root.resolve()), "remote", "get-url", remote],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    for pat in (_HTTPS_REMOTE_RE, _SSH_REMOTE_RE):
        if m := pat.match(url):
            return m.group(1)
    return None


def _is_retryable_github_error(exc: GithubException) -> bool:
    return exc.status >= 500 or exc.status in {403, 429}


def _retry_github(fn: Callable[[], Any], *, max_attempts: int = 3) -> Any:
    """Retry transient GitHub REST calls up to 3 times per Section 10 #15."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except GithubException as exc:
            last_exc = exc
            if not _is_retryable_github_error(exc) or attempt + 1 >= max_attempts:
                raise GitDeliveryError(
                    f"GitHub API error ({exc.status}): {exc.data or exc}"
                ) from exc
            time.sleep(float(2**attempt))
    raise GitDeliveryError(f"GitHub API error after {max_attempts} attempts: {last_exc}")


def push_migration_branch(
    repo_root: Path,
    branch: str,
    *,
    remote: str = "origin",
    token: str | None = None,
    force_with_lease: bool = True,
    max_attempts: int = 3,
) -> None:
    """Push `branch` to `remote` with `--force-with-lease`, keeping tokens out of argv/disk."""
    root = repo_root.resolve()
    args = ["git", "-C", str(root), "push", remote, f"refs/heads/{branch}:refs/heads/{branch}"]
    if force_with_lease:
        args.append("--force-with-lease")

    env = dict(os.environ)
    if token:
        # Ephemeral credential helper via env only; never written to .git/config or logged.
        env["PATCHWRIGHT_GH_TOKEN"] = token
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "credential.helper"
        env["GIT_CONFIG_VALUE_0"] = (
            '!f() { echo "username=x-access-token"; echo "password=$PATCHWRIGHT_GH_TOKEN"; }; f'
        )

    for attempt in range(max_attempts):
        proc = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return
        if attempt + 1 >= max_attempts:
            err = proc.stderr.strip() or proc.stdout.strip()
            if token:
                err = err.replace(token, "<REDACTED>")
            raise GitDeliveryError(f"git push of `{branch}` failed: {err}")
        time.sleep(float(2**attempt))


class GitHubDeliveryClient:
    """Idempotent GitHub PR and Issue creator/updater built on PyGithub."""

    def __init__(
        self,
        *,
        token: str,
        repo_slug: str,
        github_client: Any | None = None,
        base_url: str | None = None,
    ) -> None:
        if not token and github_client is None:
            raise GitDeliveryError("GITHUB_TOKEN is required for live GitHub delivery.")
        self.token = token
        self.repo_slug = repo_slug
        if github_client is not None:
            self._gh = github_client
        else:
            kw: dict[str, Any] = {"auth": Auth.Token(token)}
            if base_url:
                kw["base_url"] = base_url
            self._gh = Github(**kw)
        self._repo = _retry_github(lambda: self._gh.get_repo(repo_slug))

    def _ensure_labels(self, target: Any, labels: list[str]) -> None:
        if not labels:
            return
        try:
            target.add_to_labels(*labels)
        except GithubException:
            # Fine-grained tokens or read-only forks may disallow creating/setting labels
            pass

    def _find_open_pr(self, branch: str, base_branch: str) -> Any | None:
        owner = self.repo_slug.split("/", 1)[0]
        pulls = _retry_github(
            lambda: list(
                self._repo.get_pulls(state="open", head=f"{owner}:{branch}", base=base_branch)
            )
        )
        return pulls[0] if pulls else None

    def _find_open_issue_by_marker(
        self, *, spec_id: str | None = None, marker_prefix: str = "<!-- patchwright:"
    ) -> Any | None:
        issues = _retry_github(lambda: list(self._repo.get_issues(state="open")))
        for issue in issues:
            # PyGithub includes PRs in get_issues(); skip pull requests cleanly
            if getattr(issue, "pull_request", None) is not None:
                continue
            body = getattr(issue, "body", "") or ""
            if marker_prefix not in body:
                continue
            if spec_id is None or f"`{spec_id}`" in (getattr(issue, "title", "") or "") or spec_id in body:
                return issue
        return None

    def deliver_pr(
        self,
        *,
        repo_root: Path,
        branch: str,
        base_branch: str,
        spec_id: str,
        title: str,
        body: str,
        idem_key: str,
        draft: bool,
        labels: list[str] | None = None,
    ) -> DeliveryOutcome:
        """Push branch and open/refresh PR without ever creating a duplicate for the same branch."""
        existing = self._find_open_pr(branch, base_branch)
        if existing is not None and extract_idem_key(getattr(existing, "body", "")) == idem_key:
            return DeliveryOutcome(
                kind="pr",
                action="noop",
                url=existing.html_url,
                number=existing.number,
                draft=bool(getattr(existing, "draft", draft)),
                branch=branch,
                idem_key=idem_key,
                spec_id=spec_id,
            )

        push_migration_branch(
            repo_root,
            branch,
            token=self.token,
            force_with_lease=True,
        )

        if existing is not None:
            _retry_github(lambda: existing.edit(title=title, body=body))
            _retry_github(
                lambda: existing.create_issue_comment(
                    f"Patchwright refreshed this PR against updated base commit (`{idem_key}`)."
                )
            )
            return DeliveryOutcome(
                kind="pr",
                action="updated",
                url=existing.html_url,
                number=existing.number,
                draft=bool(getattr(existing, "draft", draft)),
                branch=branch,
                idem_key=idem_key,
                spec_id=spec_id,
            )

        pr = _retry_github(
            lambda: self._repo.create_pull(
                base=base_branch,
                head=branch,
                title=title,
                body=body,
                draft=draft,
            )
        )
        self._ensure_labels(pr, labels or ["patchwright"])
        return DeliveryOutcome(
            kind="pr",
            action="created",
            url=pr.html_url,
            number=pr.number,
            draft=bool(getattr(pr, "draft", draft)),
            branch=branch,
            idem_key=idem_key,
            spec_id=spec_id,
        )

    def deliver_guided_issue(
        self,
        *,
        spec_id: str,
        title: str,
        body: str,
        idem_key: str,
        labels: list[str] | None = None,
    ) -> DeliveryOutcome:
        """Create or update an idempotent Guided Issue (never duplicates open issues)."""
        existing = self._find_open_issue_by_marker(spec_id=spec_id)
        if existing is not None:
            if extract_idem_key(getattr(existing, "body", "")) == idem_key:
                return DeliveryOutcome(
                    kind="guided_issue",
                    action="noop",
                    url=existing.html_url,
                    number=existing.number,
                    idem_key=idem_key,
                    spec_id=spec_id,
                )
            _retry_github(lambda: existing.edit(title=title, body=body))
            _retry_github(
                lambda: existing.create_comment(
                    f"Patchwright refreshed this Guided Issue against updated code (`{idem_key}`)."
                )
            )
            return DeliveryOutcome(
                kind="guided_issue",
                action="updated",
                url=existing.html_url,
                number=existing.number,
                idem_key=idem_key,
                spec_id=spec_id,
            )

        issue = _retry_github(lambda: self._repo.create_issue(title=title, body=body))
        self._ensure_labels(issue, labels or ["patchwright"])
        return DeliveryOutcome(
            kind="guided_issue",
            action="created",
            url=issue.html_url,
            number=issue.number,
            idem_key=idem_key,
            spec_id=spec_id,
        )

    def deliver_digest_issue(
        self,
        *,
        title: str,
        body: str,
        idem_key: str,
        labels: list[str] | None = None,
    ) -> DeliveryOutcome:
        """Create or update the single aggregated optional-feature Digest Issue."""
        existing = self._find_open_issue_by_marker(
            spec_id=None, marker_prefix="patchwright: optional"
        )
        if existing is not None:
            if extract_idem_key(getattr(existing, "body", "")) == idem_key:
                return DeliveryOutcome(
                    kind="digest_issue",
                    action="noop",
                    url=existing.html_url,
                    number=existing.number,
                    idem_key=idem_key,
                    spec_id="digest",
                )
            _retry_github(lambda: existing.edit(title=title, body=body))
            return DeliveryOutcome(
                kind="digest_issue",
                action="updated",
                url=existing.html_url,
                number=existing.number,
                idem_key=idem_key,
                spec_id="digest",
            )

        issue = _retry_github(lambda: self._repo.create_issue(title=title, body=body))
        self._ensure_labels(issue, labels or ["patchwright", "patchwright: optional updates"])
        return DeliveryOutcome(
            kind="digest_issue",
            action="created",
            url=issue.html_url,
            number=issue.number,
            idem_key=idem_key,
            spec_id="digest",
        )
