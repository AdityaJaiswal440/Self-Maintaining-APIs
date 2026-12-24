"""Module-level clients that are created later: `global client`, or in the `__main__` block."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from patchwright.verify.l3_contract import run_l3
from patchwright.verify.l3_scopes import FileScopes
from tests.test_l3_hardening import (
    OPENAI_V1,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
)

RETIRE = "openai-model-retire-gpt-4-0613"
CALL = 'client.chat.completions.create(model="gpt-4-0613", messages=q)'
ASK = f"def ask(q):\n    return {CALL}\n\n\n"
LAZY = (
    "def ask(q):\n    global client\n    if client is None:\n        client = OpenAI()\n"
    f"    return {CALL}\n\n\n"
)
SETUP = "def setup():\n    global client\n    client = {}\n\n\n"
MAIN = 'if __name__ == "__main__":\n    client = {}\n    ask([])\n'

GOOD = {
    "lazy-in-the-same-function": "client = None\n\n\n" + LAZY,
    "lazy-with-annotation": "client: OpenAI | None = None\n\n\n" + LAZY,
    "only-declared": "client: OpenAI\n\n\n" + SETUP.format("OpenAI()") + ASK,
    "set-in-another-function": "client = None\n\n\n" + SETUP.format("OpenAI()") + ASK,
    "reset-to-none": "client = None\n\n\n" + SETUP.format("OpenAI()") + SETUP.format("None") + ASK,
    "main-block": ASK + MAIN.format("OpenAI()"),
    "main-block-after-none": "client = None\n\n\n" + ASK + MAIN.format("OpenAI()"),
    "main-block-reversed": ASK
    + MAIN.format("OpenAI()").replace('__name__ == "__main__"', '"__main__" == __name__'),
    "main-block-and-global": ASK + SETUP.format("OpenAI()") + MAIN.format("OpenAI()"),
}

NEAR_MISSES = {
    "never-created": "client = None\n\n\n" + ASK,
    "global-to-something-else": "client = None\n\n\n" + SETUP.format("make()") + ASK,
    "global-to-parameter": "client = None\n\n\n"
    + SETUP.format("x").replace("setup()", "setup(x)")
    + ASK,
    "one-of-two-is-something-else": "client = None\n\n\n"
    + SETUP.format("OpenAI()")
    + SETUP.format("Fake()")
    + ASK,
    "sync-and-async": "client = None\n\n\n"
    + SETUP.format("OpenAI()")
    + SETUP.format("AsyncOpenAI()")
    + ASK,
    "other-default": "client = make()\n\n\n" + SETUP.format("OpenAI()") + ASK,
    "false-default": "client = False\n\n\n" + SETUP.format("OpenAI()") + ASK,
    "forgot-global": "client = None\n\n\n"
    + SETUP.format("OpenAI()").replace("    global client\n", "")
    + ASK,
    "deleted": "client = None\n\n\n" + SETUP.format("OpenAI()") + "del client\n\n\n" + ASK,
    "loop-target": "client = None\n\n\n"
    + SETUP.format("OpenAI()")
    + "for client in ():\n    pass\n\n\n"
    + ASK,
    "conditional-expression": "client = None\n\n\n" + SETUP.format("OpenAI() if x else y") + ASK,
    "shadowed-by-parameter": "client = None\n\n\n"
    + SETUP.format("OpenAI()")
    + ASK.replace("ask(q)", "ask(q, client)"),
    "used-while-the-module-loads": "client = None\n\n\n"
    + SETUP.format("OpenAI()")
    + f"q = []\n{CALL}\n",
    "other-condition": ASK + MAIN.format("OpenAI()").replace('__name__ == "__main__"', "DEBUG"),
    "not-main": ASK + MAIN.format("OpenAI()").replace("==", "!="),
    "other-module-name": ASK + MAIN.format("OpenAI()").replace("__main__", "app"),
    "main-block-other-type": ASK + MAIN.format("Fake()"),
    "main-block-only-sometimes": ASK
    + 'if __name__ == "__main__":\n    if DEBUG:\n        client = OpenAI()\n    ask([])\n',
    "main-block-and-other-type": "client = Fake()\n\n\n" + ASK + MAIN.format("OpenAI()"),
}


def proven(source: str) -> bool:
    classes = frozenset({"openai.OpenAI", "openai.AsyncOpenAI"})
    tree = ast.parse(f"from openai import AsyncOpenAI, OpenAI\n\n{source}")
    scopes = FileScopes(tree, classes)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    (call,) = [c for c in calls if ast.unparse(c.func).endswith("completions.create")]
    resolved = scopes.resolve(call.func)
    return resolved is not None and resolved.dotted == "openai.OpenAI.chat.completions.create"


@pytest.mark.parametrize("name", GOOD)
def test_client_created_later_is_proven(name: str) -> None:
    assert proven(GOOD[name])


@pytest.mark.parametrize("name", NEAR_MISSES)
def test_near_misses_stay_unproven(name: str) -> None:
    assert not proven(NEAR_MISSES[name])


@pytest.mark.parametrize("name", ["lazy-in-the-same-function", "main-block"])
def test_migration_with_a_late_client_passes(name: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    source = f"from openai import OpenAI\n\n{GOOD[name]}"
    repo, plan = migrated_repo(tmp_path, RETIRE, {"app.py": source})
    assert plan.call_ids
    result = run_l3(spec=load_spec(RETIRE), plan=plan, patched_repo=repo, target_python=openai_py)
    assert result.ok, [c for c in result.checks if not c.ok]


@pytest.mark.parametrize("name", ["main-block-only-sometimes", "other-condition"])
def test_migration_with_a_near_miss_fails(name: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    source = f"from openai import AsyncOpenAI, OpenAI\n\n{NEAR_MISSES[name]}"
    repo, plan = migrated_repo(tmp_path, RETIRE, {"app.py": source})
    assert plan.call_ids
    result = run_l3(spec=load_spec(RETIRE), plan=plan, patched_repo=repo, target_python=openai_py)
    assert not result.ok


def test_api_key_set_in_the_main_block_passes(tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    source = (
        "import openai\n\n\ndef ask(q):\n"
        '    return openai.ChatCompletion.create(model="gpt-4o", messages=q)\n\n\n'
        'if __name__ == "__main__":\n    openai.api_key = "k"\n    ask([])\n'
    )
    repo, plan = migrated_repo(tmp_path, OPENAI_V1, {"app.py": source})
    result = run_l3(
        spec=load_spec(OPENAI_V1), plan=plan, patched_repo=repo, target_python=openai_py
    )
    assert result.ok, [c for c in result.checks if not c.ok]
