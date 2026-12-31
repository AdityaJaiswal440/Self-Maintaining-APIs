"""Tests for `.patchwright/evals.yaml` behavioral evaluation hook."""

from __future__ import annotations

from pathlib import Path

from patchwright.registry.loader import load_specs_from_registry
from patchwright.verify.eval_hook import run_eval_hook


def test_eval_hook_detects_o09_regression_with_replay_runner() -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-model-retire-gpt-4-0613"]
    )[0]
    repo = Path("evals/fixtures/dev/O09/repo")

    def fake_runner(model: str, _messages: list[dict[str, str]]) -> str:
        if model == "gpt-4-0613":
            return "119"
        return "The invoice total is 119 EUR."

    res = run_eval_hook(repo_root=repo, spec=spec, model_runner=fake_runner)
    assert res.status == "REGRESSION"
    assert res.cases_run == 1


def test_eval_hook_passes_when_new_model_satisfies_checks() -> None:
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-model-retire-gpt-4-0613"]
    )[0]
    repo = Path("evals/fixtures/dev/O09/repo")

    def fake_runner(_model: str, _messages: list[dict[str, str]]) -> str:
        return "119"

    res = run_eval_hook(repo_root=repo, spec=spec, model_runner=fake_runner)
    assert res.status == "PASSED"
    assert res.cases_run == 1


def test_eval_hook_unverified_without_api_key(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-model-retire-gpt-4-0613"]
    )[0]
    res = run_eval_hook(repo_root=Path("evals/fixtures/dev/O09/repo"), spec=spec)
    assert res.status == "UNVERIFIED"
