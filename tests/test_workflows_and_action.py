"""Guard tests for composite Action, Dockerfile, and GitHub Actions security invariants."""

from __future__ import annotations

from pathlib import Path

import yaml


def test_action_and_workflows_enforce_section_9_hardening() -> None:
    root = Path(__file__).resolve().parents[1]
    action_text = (root / "action.yml").read_text(encoding="utf-8")
    action = yaml.safe_load(action_text)
    assert action["runs"]["using"] == "composite"
    assert "docker.sock" not in action_text
    assert (root / "Dockerfile").is_file()
    assert (root / "docker" / "vllm-serve.sh").is_file()

    ci_text = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    assert "pull_request_target" not in ci_text
    assert "ruff check" in ci_text
    assert "pyright" in ci_text
    assert "lint-and-unit" in ci["jobs"]
    assert "sandbox-and-e2e" in ci["jobs"]
    assert "org.opencontainers.image.source" in ci_text
    assert "${{ github.repository }}" in ci_text
    assert "provenance: false" in ci_text

    sm_text = (root / ".github" / "workflows" / "self-maintain.yml").read_text(encoding="utf-8")
    sm = yaml.safe_load(sm_text)
    sm_triggers = sm.get(True, sm.get("on", {}))
    assert "pull_request_target" not in sm_triggers
    assert "docker.sock" not in sm_text
    assert sm["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
    }
