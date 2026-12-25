"""L3 follows the response of a migrated call: old dict-style access left on it must block."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.verify.l3 import L3Result, run_l3
from tests.test_l3_hardening import (
    OPENAI_V1,
    assert_accounted,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
)

HEAD = 'import openai\n\nopenai.api_key = "k"\n\n\n'
CREATE = 'openai.ChatCompletion.create(model="gpt-4o", messages=q)'


def verify(tmp_path: Path, python: Path, files: dict[str, str]) -> L3Result:
    repo, plan = migrated_repo(tmp_path, OPENAI_V1, files)
    assert plan.call_ids
    result = run_l3(spec=load_spec(OPENAI_V1), plan=plan, patched_repo=repo, target_python=python)
    assert_accounted(plan, result)
    return result


OLD_ACCESS_LEFT = {
    "helper-function": {
        "app.py": HEAD
        + 'def text(r):\n    return r["choices"][0]["message"]["content"]\n\n\n'
        + f"def ask(q):\n    return text({CREATE})\n"
    },
    "helper-gets-variable-by-keyword": {
        "app.py": HEAD
        + 'def text(*, r):\n    return r["choices"]\n\n\n'
        + f"def ask(q):\n    resp = {CREATE}\n    return text(r=resp)\n"
    },
    "helper-in-another-file": {
        "helpers.py": 'def text(r):\n    return r["choices"][0]\n',
        "app.py": "from helpers import text as get_text\n"
        + HEAD
        + f"def ask(q):\n    resp = {CREATE}\n    return get_text(resp)\n",
    },
    "caller-of-the-wrapper": {
        "app.py": HEAD + f"def ask(q):\n    return {CREATE}\n",
        "web.py": 'from app import ask\n\n\ndef page(q):\n    r = ask(q)\n    return r["choices"]\n',
    },
    "caller-of-a-method": {
        "app.py": HEAD + f"class Bot:\n    def ask(self, q):\n        return {CREATE}\n",
        "web.py": 'def page(bot, q):\n    return bot.ask(q)["choices"][0]\n',
    },
    "renamed-variable": {
        "app.py": HEAD + f'def ask(q):\n    a = {CREATE}\n    b = a\n    return b["choices"]\n'
    },
    "part-of-the-response": {
        "app.py": HEAD
        + "def body(m):\n    return m['content']\n\n\n"
        + f"def ask(q):\n    r = {CREATE}\n    return body(r.choices[0].message)\n"
    },
    "dict-get": {"app.py": HEAD + f'def ask(q):\n    r = {CREATE}\n    return r.get("choices")\n'},
    "in-check": {"app.py": HEAD + f'def ask(q):\n    r = {CREATE}\n    return "choices" in r\n'},
    "json-dumps": {
        "app.py": "import json\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n    return json.dumps(r)\n"
    },
    "fastapi-json-response": {
        "app.py": "from fastapi.responses import JSONResponse\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n    return JSONResponse(content=r)\n"
    },
    "starlette-json-response": {
        "app.py": "from starlette.responses import JSONResponse\n"
        + HEAD
        + f'def ask(q):\n    r = {CREATE}\n    return JSONResponse({{"usage": r.usage}})\n'
    },
    "django-json-response": {
        "app.py": "from django.http import JsonResponse\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n    return JsonResponse(r)\n"
    },
    "stored-on-self": {
        "app.py": HEAD
        + f"class Bot:\n    def ask(self, q):\n        self.last = {CREATE}\n\n"
        + '    def text(self):\n        return self.last["choices"]\n'
    },
    "stored-in-a-list": {
        "app.py": HEAD
        + f"def ask(q):\n    out = []\n    out.append({CREATE})\n"
        + '    return [r["choices"] for r in out]\n'
    },
    "streamed-chunks": {
        "app.py": HEAD
        + 'def ask(q):\n    r = openai.ChatCompletion.create(model="gpt-4o", messages=q, stream=True)\n'
        + '    for chunk in r:\n        print(show(chunk))\n\n\ndef show(c):\n    return c["choices"]\n'
    },
    "passed-to-a-callback-we-cannot-follow": {
        "app.py": HEAD
        + f"def ask(q, done):\n    done({CREATE})\n\n\n"
        + 'def on_done(r):\n    print(r["choices"])\n'
    },
}


@pytest.mark.parametrize("name", OLD_ACCESS_LEFT)
def test_old_style_access_left_on_the_response_is_uncovered(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    result = verify(tmp_path, openai_py, OLD_ACCESS_LEFT[name])
    assert not result.ok
    assert result.uncovered_call_ids
    assert any("old-style" in c.detail.lower() for c in result.checks if not c.ok)


NO_OLD_ACCESS = {
    "direct-access-is-migrated": {
        "app.py": HEAD
        + f'def ask(q):\n    r = {CREATE}\n    return r["choices"][0]["message"]["content"]\n'
    },
    "helper-uses-attributes": {
        "app.py": HEAD
        + "def text(r):\n    return r.choices[0].message.content\n\n\n"
        + f"def ask(q):\n    return text({CREATE})\n"
    },
    "unrelated-dicts-with-the-same-keys": {
        "app.py": HEAD
        + f"def ask(q):\n    r = {CREATE}\n    return r.choices[0].message.content\n\n\n"
        + 'def label(row):\n    return row["id"] + row["message"]\n'
    },
    "response-returned-but-unrelated-dict-access": {
        "app.py": HEAD + f"def ask(q):\n    return {CREATE}\n",
        "db.py": 'def label(row):\n    return row["id"], row.get("content")\n',
    },
    "content-is-json-and-read-as-a-dict": {
        "app.py": "import json\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n    data = json.loads(r.choices[0].message.content)\n"
        + '    return data["choices"]\n'
    },
    "variable-reused-for-a-plain-dict": {
        "app.py": "import json\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n    r = json.loads(r.choices[0].message.content)\n"
        + "    return first(r)\n\n\n"
        + 'def first(d):\n    return d["id"]\n'
    },
    "logged-and-stored": {
        "app.py": "import logging\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n    logging.info('got %s', r)\n    print(r)\n"
        + '    return {"answer": r.choices[0].message.content}["answer"]\n'
    },
    "answer-in-a-json-response": {
        "app.py": "from fastapi.responses import JSONResponse\n"
        + HEAD
        + f"def ask(q):\n    r = {CREATE}\n"
        + '    return JSONResponse(content={"answer": r.choices[0].message.content})\n'
    },
    "unknown-callback-but-no-old-access-anywhere": {
        "app.py": HEAD + f"def ask(q, done):\n    done({CREATE})\n"
    },
    "old-access-only-in-a-test-file": {
        "app.py": HEAD + f"def ask(q):\n    return {CREATE}\n",
        "test_app.py": 'import app\n\n\ndef test_ask():\n    assert app.ask([])["id"] == "x"\n',
    },
}


@pytest.mark.parametrize("name", NO_OLD_ACCESS)
def test_migration_without_old_style_access_is_not_blocked(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    result = verify(tmp_path, openai_py, NO_OLD_ACCESS[name])
    assert result.ok, [c for c in result.checks if not c.ok]


def test_only_the_call_whose_response_is_misused_is_uncovered(
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    files = {
        "app.py": HEAD
        + 'def text(r):\n    return r["choices"]\n\n\n'
        + f"def bad(q):\n    return text({CREATE})\n\n\n"
        + f"def good(q):\n    r = {CREATE}\n    return r.choices[0].message.content\n"
    }
    result = verify(tmp_path, openai_py, files)
    assert len(result.uncovered_call_ids) == 1
