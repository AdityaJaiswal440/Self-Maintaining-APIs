"""Module-level clients that are created later: `global client`, or in the `__main__` block."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from patchwright.verify.l3 import run_l3
from patchwright.verify.l3.scopes import FileScopes
from tests.test_l3_hardening import (
    OPENAI_V1,
    STRIPE_CLIENT,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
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


# ---------- the patch must not create a new way for the client to be missing ----------
OLD = '    return openai.ChatCompletion.create(model="gpt-4o", messages=q)\n\n\n'
V0_ASK = f"def ask(q):\n{OLD}"
V0_LAZY = "client = None\n\n\ndef setup():\n    global client\n    client = OpenAI()\n\n\n"
V0_MAIN = 'if __name__ == "__main__":\n    {}\n    ask([])\n'
KEY = 'openai.api_key = "k"'
V0_HEAD = "import os\n\nimport openai\nfrom openai import OpenAI\n\n"

PATCH_MAKES_IT_MISSING = {
    "key-set-in-the-main-block": V0_ASK + V0_MAIN.format(KEY),
    "key-set-in-a-branch-of-the-main-block": V0_ASK
    + f"if __name__ == '__main__':\n    if ask:\n        {KEY}\n    ask([])\n",
    "key-set-in-another-branch": V0_ASK + f"if ask:\n    {KEY}\n",
    "used-by-a-method": f"class Bot:\n    def ask(self, q):\n    {OLD}".replace("\n\n\n", "\n\n")
    + V0_MAIN.format(KEY),
    "used-by-a-lambda": 'ask = lambda q: openai.ChatCompletion.create(model="gpt-4o", messages=q)\n'
    + V0_MAIN.format(KEY),
    "key-set-behind-a-global": "client = None\n\n\ndef setup():\n    global client\n"
    f"    {KEY}\n\n\n{V0_ASK}",
    "module-key-that-main-replaces": f"openai.api_key = os.getenv('K')\n\n\n{V0_ASK}"
    + V0_MAIN.format(KEY),
    "second-client-behind-a-global": V0_LAZY
    + f"def reset():\n    global client\n    {KEY}\n\n\n"
    + V0_ASK,
    "key-in-main-next-to-an-existing-client": V0_ASK
    + V0_MAIN.format(f"client = OpenAI()\n    {KEY}"),
}


def _sim_late_client_repo(tmp_path: Path, spec_id: str, orig: str) -> tuple[Path, object]:
    """Simulate the legacy naive KEY -> client rewrite so L3's late-client checks remain covered."""
    from patchwright.discovery import PythonAdapter
    from patchwright.patch.diff_utils import unified_diff_git
    from patchwright.schemas import FilePatch, PatchPlan, PatchRole

    repo = tmp_path / "sim"
    repo.mkdir()
    (repo / "app.py").write_text(orig, encoding="utf-8")
    spec = load_spec(spec_id)
    disc = PythonAdapter().discover(repo, [spec])
    if spec_id == OPENAI_V1:
        patched = (
            orig.replace(
                'openai.ChatCompletion.create(model="gpt-4o", messages=q)',
                'client.chat.completions.create(model="gpt-4o", messages=q)',
            )
            .replace('openai.api_key = "k"', 'client = OpenAI(api_key="k")')
            .replace("openai.api_key = os.getenv('K')", "client = OpenAI(api_key=os.getenv('K'))")
        )
    else:
        patched = orig.replace(
            "stripe.Customer.create(email=q)",
            'client.v1.customers.create(params={"email": q})',
        ).replace("stripe.api_key = 'k'", "client = StripeClient(api_key='k')")
    if "client = " not in patched:
        patched = patched.replace("import openai\n", "import openai\nclient = OpenAI()\n")
    (repo / "app.py").write_text(patched, encoding="utf-8")
    sim_plan = PatchPlan(
        plan_id="sim-late-plan",
        spec_id=spec.spec_id,
        call_ids=[c.call_id for c in disc.call_sites],
        call_site_evidence=disc.call_sites,
        patches=[
            FilePatch(
                file="app.py",
                kind="libcst_transform",
                rule_id="sim-late",
                hunks=[unified_diff_git("app.py", orig, patched)],
                role=PatchRole.CALL_SITE,
                tier="A_deterministic",
            )
        ],
        token_budget_in=0,
        token_budget_out=0,
    )
    return repo, sim_plan


@pytest.mark.parametrize("name", PATCH_MAKES_IT_MISSING)
def test_client_the_patch_creates_late_fails(name: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    orig = V0_HEAD + PATCH_MAKES_IT_MISSING[name]
    repo, plan = _sim_late_client_repo(tmp_path, OPENAI_V1, orig)
    assert plan.call_ids
    spec = load_spec(OPENAI_V1)
    result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    assert not result.ok
    found = [c for c in result.checks if c.call_id.startswith("client:app.py:")]
    assert found, result.checks
    lines = (repo / "app.py").read_text(encoding="utf-8").splitlines()
    assert all("client" in lines[int(c.call_id.rsplit(":", 1)[1]) - 1] for c in found)


STILL_FINE = {
    "module-key": f"{KEY}\n\n\n{V0_ASK}",
    "used-only-inside-the-main-block": f"if __name__ == '__main__':\n    {KEY}\n    q = []\n"
    + OLD.replace("return ", "print(").replace("=q)", "=q))"),
    "function-inside-the-main-block": f"if __name__ == '__main__':\n    {KEY}\n\n    def ask(q):\n    "
    + OLD.rstrip("\n")
    + "\n\n    ask([])\n",
    "key-set-in-the-function-that-uses-it": f"def ask(q):\n    {KEY}\n{OLD}",
    "existing-late-client-of-another-name": V0_LAZY.replace("client", "other")
    + f"{KEY}\n\n\n{V0_ASK}",
}


@pytest.mark.parametrize("name", STILL_FINE)
def test_client_that_cannot_be_missing_passes(name: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    repo, plan = migrated_repo(tmp_path, OPENAI_V1, {"app.py": V0_HEAD + STILL_FINE[name]})
    assert plan.call_ids
    spec = load_spec(OPENAI_V1)
    result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=openai_py)
    assert result.ok, [c for c in result.checks if not c.ok]


STRIPE_ASK = "def ask(q):\n    return stripe.Customer.create(email=q)\n\n\n"


@pytest.mark.parametrize(
    "body",
    [
        # The old call did not use `client`; the patch makes it depend on setup() being called.
        "client = None\n\n\ndef setup():\n    global client\n    client = StripeClient('k')\n\n\n"
        + STRIPE_ASK,
        STRIPE_ASK + V0_MAIN.format("stripe.api_key = 'k'"),
    ],
    ids=["old-call-moved-onto-a-lazy-client", "key-set-in-the-main-block"],
)
def test_stripe(body: str, tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    source = f"import stripe\nfrom stripe import StripeClient\n\n{body}"
    repo, plan = _sim_late_client_repo(tmp_path, STRIPE_CLIENT, source)
    assert plan.call_ids
    spec = load_spec(STRIPE_CLIENT)
    result = run_l3(spec=spec, plan=plan, patched_repo=repo, target_python=stripe_py)
    assert not result.ok
    assert any(c.call_id.startswith("client:app.py:") for c in result.checks), result.checks
