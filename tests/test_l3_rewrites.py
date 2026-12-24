"""`r["x"]` may only become `r.x` where `r` is proven to be an SDK response."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.verify.l3_contract import L3Result, run_l3
from tests.test_l3_hardening import (
    OPENAI_V1,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)

HEAD = (
    'import openai\nimport requests\n\nopenai.api_key = "k"\n\n\ndef ask(q):\n'
    '    r = openai.ChatCompletion.create(model="gpt-4o", messages=q)\n'
    '    return r["choices"][0]["message"]["content"]\n\n\n'
)
CREATE = 'openai.ChatCompletion.create(model="gpt-4o", messages=q)'


def check(tmp_path: Path, python: Path, extra: str) -> tuple[L3Result, str]:
    repo, plan = migrated_repo(tmp_path, OPENAI_V1, {"app.py": HEAD + extra})
    text = (repo / "app.py").read_text(encoding="utf-8")
    result = run_l3(spec=load_spec(OPENAI_V1), plan=plan, patched_repo=repo, target_python=python)
    return result, text


def rewrites(result: L3Result) -> list[str]:
    return [c.call_id for c in result.checks if c.call_id.startswith("rewrite:")]


@pytest.mark.parametrize(
    "body",
    [
        'def other(q):\n    r = requests.get(q).json()\n    return r["id"]\n',
        'def other(r):\n    return r["id"]\n',
        'def other(q):\n    r = {"id": q}\n    r["id"] = 1\n    return r\n',
        'def other(q):\n    for r in q:\n        print(r["name"])\n',
        'def other(q):\n    return [r["name"] for r in q]\n',
        "other = lambda r: r['name']\n",
        f'def other(q, x):\n    if x:\n        r = {CREATE}\n    else:\n        r = x\n    return r["id"]\n',
        f'def other(q, x):\n    r = {CREATE}\n    r = x.load()\n    return r["id"]\n',
        f'def other(q, x):\n    r = {CREATE}\n    return r["metadata"]["name"]\n',
        f'def other(q, x):\n    r = {CREATE}\n    return r[x]["name"]\n',
    ],
)
def test_a_rewrite_on_anything_else_fails(body: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    result, text = check(tmp_path, openai_py, body)
    assert "r.id" in text or ".name" in text  # the engine did rewrite it
    assert not result.ok
    lines = text.splitlines()
    assert rewrites(result)
    for call_id in rewrites(result):
        line = lines[int(call_id.rsplit(":", 1)[1]) - 1]
        assert "r.id" in line or ".name" in line, line
        assert call_id in result.uncovered_call_ids


@pytest.mark.parametrize(
    "body",
    [
        "",
        f'def other(q):\n    r = {CREATE}\n    print(r["usage"]["total_tokens"])\n    return r["id"]\n',
        f'def other(q, x):\n    if x:\n        r = {CREATE}\n    else:\n        r = {CREATE}\n    return r["id"]\n',
        f'def other(q, x):\n    r = x\n    r = {CREATE}\n    return r["id"]\n',
        f'def other(q):\n    r = {CREATE}\n    return [r["choices"][i]["text"] for i in (0,)] and r["id"]\n',
        "def other(r):\n    return r.id\n",  # was like this before the patch
        'def other(r):\n    return r["unrelated"]\n',
    ],
)
def test_rewrites_on_a_response_pass(body: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    result, _ = check(tmp_path, openai_py, body)
    assert not rewrites(result), [c for c in result.checks if not c.ok]
