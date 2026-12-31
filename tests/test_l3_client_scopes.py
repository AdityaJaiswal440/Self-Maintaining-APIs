"""L3 only accepts a call as an SDK call if the name is provably the SDK client in that scope."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from patchwright.verify.l3 import L3Result, run_l3
from patchwright.verify.l3.scopes import FileScopes
from tests.test_l3_hardening import (
    OPENAI_V1,
    assert_accounted,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
)

RETIRE = "openai-model-retire-gpt-4-0613"
OLD_CALL = 'openai.ChatCompletion.create(model="gpt-4o", messages=q)'
CALL = 'client.chat.completions.create(model="gpt-4-0613", messages=q)'


def verify(tmp_path: Path, python: Path, spec_id: str, source: str) -> tuple[L3Result, int]:
    repo, plan = migrated_repo(tmp_path, spec_id, {"app.py": source})
    assert plan.call_ids, "the fixture must have a planned call"
    result = run_l3(spec=load_spec(spec_id), plan=plan, patched_repo=repo, target_python=python)
    assert_accounted(plan, result)
    return result, len(plan.call_ids)


V0 = 'import openai\n\nopenai.api_key = "k"\n\n\n'

UNPROVEN_V0 = {
    "parameter": V0 + f"def ask(q, client):\n    return {OLD_CALL}\n",
    "keyword-only-parameter": V0 + f"def ask(q, *, client=None):\n    return {OLD_CALL}\n",
    "local-variable": V0 + f"def ask(q):\n    client = find_customer(q)\n    return {OLD_CALL}\n",
    "loop-variable": V0 + f"def ask(q):\n    for client in q:\n        {OLD_CALL}\n",
    "with-target": V0 + f"def ask(q):\n    with open(q) as client:\n        {OLD_CALL}\n",
    "enclosing-function": V0
    + f"def outer(client):\n    def ask(q):\n        return {OLD_CALL}\n    return ask\n",
    "comprehension": V0 + f"def ask(q):\n    return [{OLD_CALL} for client in q]\n",
    "lambda-parameter": V0 + f"ask = lambda q, client: {OLD_CALL}\n",
    "client-is-local-to-another-method": (
        "import openai\n\n\nclass Bot:\n    def __init__(self):\n        openai.api_key = 'k'\n\n"
        f"    def ask(self, q):\n        return {OLD_CALL}\n"
    ),
    "client-only-set-in-one-branch": (
        "import os\n\nimport openai\n\nif os.environ.get('K'):\n    openai.api_key = 'k'\n\n\n"
        f"def ask(q):\n    return {OLD_CALL}\n"
    ),
}


@pytest.mark.parametrize("name", UNPROVEN_V0)
def test_name_that_is_not_provably_the_client_is_uncovered(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    if name in {"client-is-local-to-another-method", "client-only-set-in-one-branch"}:
        from patchwright.discovery import PythonAdapter
        from patchwright.patch.diff_utils import unified_diff_git
        from patchwright.schemas import FilePatch, PatchPlan, PatchRole

        source = UNPROVEN_V0[name]
        repo = tmp_path / "sim"
        repo.mkdir()
        (repo / "app.py").write_text(source, encoding="utf-8")
        spec = load_spec(OPENAI_V1)
        disc = PythonAdapter().discover(repo, [spec])
        patched = (
            source.replace("import openai\n", "from openai import OpenAI\n")
            .replace(OLD_CALL, 'client.chat.completions.create(model="gpt-4o", messages=q)')
            .replace("openai.api_key = 'k'", "client = OpenAI(api_key='k')")
        )
        (repo / "app.py").write_text(patched, encoding="utf-8")
        plan = PatchPlan(
            plan_id="sim-scope",
            spec_id=spec.spec_id,
            call_ids=[c.call_id for c in disc.call_sites],
            call_site_evidence=disc.call_sites,
            patches=[
                FilePatch(
                    file="app.py",
                    kind="libcst_transform",
                    rule_id="sim-scope",
                    hunks=[unified_diff_git("app.py", source, patched)],
                    role=PatchRole.CALL_SITE,
                    tier="A_deterministic",
                )
            ],
            token_budget_in=0,
            token_budget_out=0,
        )
        result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
        assert not result.ok
        assert result.uncovered_call_ids
        return

    result, _ = verify(tmp_path, openai_py, OPENAI_V1, UNPROVEN_V0[name])
    assert not result.ok
    assert result.uncovered_call_ids


def v1(body: str) -> str:
    return "from openai import OpenAI\n\n\n" + body


REBOUND = {
    "class-default-none-only-replaced-sometimes": v1(
        "class Bot:\n    client = None\n\n    def connect(self):\n        self.client = OpenAI()\n\n"
        f"    def ask(self, q):\n        return self.{CALL}\n"
    ),
    "module-client-rebound": v1(
        f"client = OpenAI()\nclient = wrap(client)\n\n\ndef ask(q):\n    return {CALL}\n"
    ),
    "self-client-rebound": v1(
        "class Bot:\n    def __init__(self):\n        self.client = OpenAI()\n\n"
        "    def swap(self, other):\n        self.client = other\n\n"
        f"    def ask(self, q):\n        return self.{CALL}\n"
    ),
}


@pytest.mark.parametrize("name", REBOUND)
def test_client_rebound_to_something_unknown_is_uncovered(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    result, _ = verify(tmp_path, openai_py, RETIRE, REBOUND[name])
    assert not result.ok
    assert result.uncovered_call_ids


PROVEN = {
    "module-client": v1(f"client = OpenAI()\n\n\ndef ask(q):\n    return {CALL}\n"),
    "module-client-below-the-function": v1(
        f"def ask(q):\n    return {CALL}\n\n\nclient = OpenAI()\n"
    ),
    "local-client": v1(f"def ask(q):\n    client = OpenAI()\n    return {CALL}\n"),
    "other-function-uses-the-name": v1(
        f"client = OpenAI()\n\n\ndef name(client):\n    return client.name\n\n\ndef ask(q):\n    return {CALL}\n"
    ),
    "self-client": v1(
        "class Bot:\n    def __init__(self):\n        self.client = OpenAI()\n\n"
        f"    def ask(self, q):\n        return self.{CALL}\n"
    ),
    "class-default-none-replaced-in-init": v1(
        "class Bot:\n    client = None\n\n    def __init__(self):\n        self.client = OpenAI()\n\n"
        f"    def ask(self, q):\n        return self.{CALL}\n"
    ),
    "two-classes-with-different-clients": v1(
        "class Db:\n    def __init__(self, c):\n        self.client = c\n\n\n"
        "class Bot:\n    def __init__(self):\n        self.client = OpenAI()\n\n"
        f"    def ask(self, q):\n        return self.{CALL}\n"
    ),
    "inherited-self-client": v1(
        "class Base:\n    def __init__(self):\n        self.client = OpenAI()\n\n\n"
        f"class Bot(Base):\n    def ask(self, q):\n        return self.{CALL}\n"
    ),
    "both-branches": v1(
        "def ask(q, key):\n    if key:\n        client = OpenAI(api_key=key)\n    else:\n"
        f"        client = OpenAI()\n    return {CALL}\n"
    ),
    "comprehension-over-questions": v1(
        "client = OpenAI()\n\n\ndef ask(qs):\n    return [" + CALL + " for q in qs]\n"
    ),
}


@pytest.mark.parametrize("name", PROVEN)
def test_provable_client_still_passes(name: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    result, _ = verify(tmp_path, openai_py, RETIRE, PROVEN[name])
    assert result.ok, [c for c in result.checks if not c.ok]


def test_shadowed_sdk_module_is_uncovered(tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    source = v1(f"def ask(q, OpenAI):\n    client = OpenAI()\n    return {CALL}\n")
    result, _ = verify(tmp_path, openai_py, RETIRE, source)
    assert not result.ok


# Discovery does not plan these forms yet, so they are checked on the resolver itself.
@pytest.mark.parametrize(
    ("body", "proven"),
    [
        (f"def ask(q, client: OpenAI):\n    return {CALL}\n", True),
        (f'def ask(q, client: "OpenAI"):\n    return {CALL}\n', True),
        (f"def ask(q, client: Customer):\n    return {CALL}\n", False),
        (f"def ask(q, client: OpenAI | None = None):\n    return {CALL}\n", False),
        (f"def ask(q):\n    with OpenAI() as client:\n        return {CALL}\n", True),
        (f"client = None\n\n\ndef ask(q):\n    return {CALL}\n", False),
        (f"def ask(q):\n    x = {CALL}\n    client = OpenAI()\n    return x\n", False),
        (
            (
                "def ask(q):\n    def swap():\n        nonlocal client\n        client = q\n\n"
                f"    client = OpenAI()\n    swap()\n    return {CALL}\n"
            ),
            False,
        ),
    ],
)
def test_resolver_on_other_ways_to_get_a_client(body: str, proven: bool) -> None:
    tree = ast.parse(v1(body))
    scopes = FileScopes(tree, frozenset({"openai.OpenAI"}))
    call = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and "completions" in ast.unparse(n.func)
    )
    resolved = scopes.resolve(call.func)
    assert (resolved is not None) is proven
    if resolved:
        assert resolved.dotted == "openai.OpenAI.chat.completions.create"
