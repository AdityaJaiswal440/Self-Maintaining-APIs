"""Tests for O04 direct error constructor guard."""

from pathlib import Path

from patchwright.blast.classifier import classify_blast_radius
from patchwright.discovery.python_adapter import PythonAdapter
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas.models import BlastClass


def test_direct_error_constructor_routes_to_guided_issue(tmp_path: Path) -> None:
    """Direct calls to openai.error.RateLimitError(...) must clamp confidence and route to Guided Issue."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "errors.py").write_text(
        "import openai\n"
        "from openai.error import RateLimitError\n\n"
        "def fail():\n"
        "    try:\n"
        "        return openai.ChatCompletion.create(model='gpt-4', messages=[])\n"
        "    except openai.error.RateLimitError as exc:\n"
        "        raise RateLimitError('rate limited') from exc\n",
        encoding="utf-8",
    )
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    discovery = PythonAdapter().discover(repo, [spec])
    call_evidences = [
        e for e in discovery.call_sites if e.raw_symbol_text == "RateLimitError"
    ]
    assert call_evidences
    assert all(e.confidence <= 0.45 for e in call_evidences)

    assessment = classify_blast_radius(repo_root=repo, spec=spec, discovery=discovery)
    assert assessment.verdict == BlastClass.GUIDED_ISSUE_ONLY
