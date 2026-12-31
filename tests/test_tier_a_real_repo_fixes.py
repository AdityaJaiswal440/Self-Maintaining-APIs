"""Regression tests for Phase 4B.3 real-repo codemod fixes."""

from __future__ import annotations

from pathlib import Path

from patchwright.delivery import apply_patch_plan
from patchwright.discovery import PythonAdapter
from patchwright.patch import build_tier_a_patch_plan
from patchwright.verify.l3 import run_l3
from tests.test_l3_hardening import OPENAI_V1, load_spec, openai_py  # noqa: F401


def test_openai_organization_and_api_base_move_into_client(
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    spec = load_spec(OPENAI_V1)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "chat.py").write_text(
        "import os\nimport openai\n\n"
        'openai.api_key = os.environ["OPENAI_API_KEY"]\n'
        'openai.organization = "org-123"\n'
        'openai.api_base = "https://proxy.example.com/v1"\n\n'
        "def ask(q: list):\n"
        '    return openai.ChatCompletion.create(model="gpt-4o", messages=q)\n',
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
    apply_patch_plan(repo, plan)
    patched = (repo / "chat.py").read_text(encoding="utf-8")
    assert 'organization="org-123"' in patched
    assert 'base_url="https://proxy.example.com/v1"' in patched
    assert "openai.organization" not in patched
    assert "openai.api_base" not in patched

    res = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    assert res.ok, [c for c in res.checks if not c.ok]


def test_scoped_response_access_ignores_other_function_dict(
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    spec = load_spec(OPENAI_V1)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        "import openai\nimport requests\n\n"
        'openai.api_key = "sk-test"\n\n'
        "def ask(q: list):\n"
        '    resp = openai.ChatCompletion.create(model="gpt-4o", messages=q)\n'
        '    return resp["choices"][0]["message"]["content"]\n\n'
        "def fetch_user(url: str):\n"
        "    resp = requests.get(url).json()\n"
        '    return resp["id"]\n',
        encoding="utf-8",
    )
    disc = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
    apply_patch_plan(repo, plan)
    patched = (repo / "app.py").read_text(encoding="utf-8")
    assert "resp.choices[0].message.content" in patched
    assert 'return resp["id"]' in patched

    res = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    assert res.ok, [c for c in res.checks if not c.ok]
