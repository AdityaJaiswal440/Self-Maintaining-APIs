"""L3 looks for old usage that the plan never covered, such as calls on AsyncOpenAI."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from patchwright import cli
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas import StaleMockDiagnosis, ToolResult, ToolStatus
from patchwright.verify.env_prep import Environments
from patchwright.verify.l1_static import L1Result
from patchwright.verify.l2 import L2Result
from patchwright.verify.l3_contract import L3Result, run_l3
from tests.test_l3_hardening import (
    INVOICE,
    OPENAI_V1,
    STRIPE_CLIENT,
    load_spec,
    migrate,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)
from tests.test_phase2_e2e_o01_o05 import _git

MAX_TOKENS = "openai-max-completion-tokens"
RETIRE = "openai-model-retire-gpt-4-0613"
PIN = "stripe-api-version-pin"

SYNC = (
    "from openai import AsyncOpenAI, OpenAI\n\na = AsyncOpenAI()\nb = OpenAI()\n\n\n"
    'def n(q):\n    return b.chat.completions.create(model="gpt-4-0613", messages=q, {kw})\n\n\n'
)
INVOICE_OK = (
    "import stripe\n\n\ndef one(c):\n"
    '    return stripe.Invoice.create(customer=c, billing="send_invoice")\n\n\n'
)
V0 = (
    'import openai\n\nopenai.api_key = "k"\n\n\n'
    'def ask(q):\n    return openai.ChatCompletion.create(model="gpt-4o", messages=q)\n\n\n'
)


def create(receiver: str, args: str) -> str:
    return f"{receiver}.chat.completions.create(messages=q, {args})"


TOKENS = SYNC.format(kw="max_tokens=5")
MODEL = SYNC.format(kw="max_completion_tokens=5")

LEFTOVERS = {
    "async-client-kwarg": (
        MAX_TOKENS,
        TOKENS
        + "async def m(q):\n    return await "
        + create("a", 'model="o1", max_tokens=5')
        + "\n",
        "max_tokens",
    ),
    "async-client-kwarg-in-a-dict": (
        MAX_TOKENS,
        TOKENS
        + 'async def m(q):\n    extra = {"max_tokens": 5}\n'
        + "    return await "
        + create("a", 'model="o1", **extra')
        + "\n",
        "max_tokens",
    ),
    "async-client-kwargs-we-cannot-see": (
        MAX_TOKENS,
        TOKENS + "async def m(q, **kw):\n    return await " + create("a", "**kw") + "\n",
        "cannot",
    ),
    "async-client-kwarg-added-through-another-name": (
        MAX_TOKENS,
        TOKENS
        + 'async def m(q):\n    extra = {"top_p": 1}\n    other = extra\n'
        + '    other["max_tokens"] = 5\n    return await '
        + create("a", 'model="o1", **extra')
        + "\n",
        "cannot",
    ),
    "async-client-model-passed-twice": (
        RETIRE,
        MODEL
        + "async def m(q):\n    return await "
        + create("a", 'model="gpt-4-0613", **dict({"model": "gpt-4o"})')
        + "\n",
        "cannot",
    ),
    "client-from-an-untyped-parameter": (
        MAX_TOKENS,
        TOKENS + "def m(q, llm):\n    return " + create("llm", 'model="o1", max_tokens=5') + "\n",
        "max_tokens",
    ),
    "async-client-retired-model": (
        RETIRE,
        MODEL + "async def m(q):\n    return await " + create("a", 'model="gpt-4-0613"') + "\n",
        "gpt-4-0613",
    ),
    "async-client-retired-model-from-a-constant": (
        RETIRE,
        MODEL
        + 'MODEL = "gpt-4-0613"\n\n\n'
        + "async def m(q):\n    return await "
        + create("a", "model=MODEL")
        + "\n",
        "gpt-4-0613",
    ),
    "async-client-retired-model-as-default-argument": (
        RETIRE,
        MODEL
        + 'async def m(q, model="gpt-4-0613"):\n'
        + "    return await "
        + create("a", "model=model")
        + "\n",
        "gpt-4-0613",
    ),
    "acreate": (
        OPENAI_V1,
        V0
        + "async def m(q):\n    return await openai.ChatCompletion.acreate("
        + 'model="gpt-4o", messages=q)\n',
        "acreate",
    ),
    "function-handed-around": (
        OPENAI_V1,
        V0 + "def m(run):\n    return run(openai.ChatCompletion.create)\n",
        "ChatCompletion.create",
    ),
    "stripe-async-method": (
        INVOICE,
        INVOICE_OK
        + "async def m(c):\n    return await stripe.Invoice.create_async("
        + 'customer=c, billing="send_invoice")\n',
        "billing",
    ),
    "stripe-getattr": (
        INVOICE,
        INVOICE_OK
        + 'def m(c):\n    return getattr(stripe, "Invoice").create('
        + 'customer=c, billing="send_invoice")\n',
        "billing",
    ),
}


def check(tmp_path: Path, python: Path, spec_id: str, files: dict[str, str]) -> L3Result:
    repo = tmp_path / "repo"
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    plan = migrate(repo, load_spec(spec_id))
    assert plan.call_ids, "the fixture must have a planned call"
    return run_l3(spec=load_spec(spec_id), plan=plan, patched_repo=repo, target_python=python)


@pytest.mark.parametrize("name", LEFTOVERS)
def test_old_usage_outside_the_plan_fails_closed(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
    stripe_py: Path,  # noqa: F811
) -> None:
    spec_id, source, expected = LEFTOVERS[name]
    python = openai_py if spec_id.startswith("openai") else stripe_py
    result = check(tmp_path, python, spec_id, {"app.py": source})
    assert not result.ok
    leftovers = [c for c in result.checks if c.call_id.startswith("leftover:app.py:")]
    assert leftovers and expected in leftovers[0].detail
    assert leftovers[0].call_id in result.uncovered_call_ids


def test_leftover_in_another_file_is_found(tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    other = (
        "from openai import AsyncOpenAI\n\n\nclass Bot:\n    def __init__(self):\n"
        "        self.llm = AsyncOpenAI()\n\n    async def ask(self, q):\n"
        "        return await " + create("self.llm", 'model="o1", max_tokens=5') + "\n"
    )
    result = check(tmp_path, openai_py, MAX_TOKENS, {"app.py": TOKENS, "bots/svc.py": other})
    assert [c.call_id for c in result.checks if not c.ok] == ["leftover:bots/svc.py:9"]


NOT_LEFTOVERS = {
    "async-client-already-migrated": (
        MAX_TOKENS,
        TOKENS
        + "async def m(q):\n"
        + "    return await "
        + create("a", 'model="o1", max_completion_tokens=5')
        + "\n",
        {},
    ),
    "another-vendors-client": (
        MAX_TOKENS,
        "from groq import Groq\n"
        + TOKENS
        + "g = Groq()\n\n\ndef m(q):\n    return "
        + create("g", 'model="llama", max_tokens=5')
        + "\n",
        {},
    ),
    "old-usage-only-in-tests": (
        MAX_TOKENS,
        TOKENS,
        {
            "tests/helper.py": "from openai import AsyncOpenAI\n\na = AsyncOpenAI()\nq = []\n"
            + "x = "
            + create("a", 'model="o1", max_tokens=5')
            + "\n"
        },
    ),
    "unrelated-stripe-calls": (
        INVOICE,
        INVOICE_OK
        + 'def m(c):\n    stripe.Customer.create(email="a", billing="x")\n'
        + '    return stripe.Invoice.create(customer=c, collection_method="send_invoice")\n',
        {},
    ),
    "async-client-with-another-model": (
        RETIRE,
        MODEL + "async def m(q):\n    return await " + create("a", 'model="gpt-4o-mini"') + "\n",
        {},
    ),
    "all-pins-updated": (
        PIN,
        'import stripe\n\nstripe.api_version = "2020-08-27"\nH = {"Stripe-Version": "2020-08-27"}\n',
        {},
    ),
    "client-migration": (
        STRIPE_CLIENT,
        'import stripe\n\nstripe.api_key = "k"\n\n\ndef m(e):\n    return stripe.Customer.create(email=e)\n',
        {},
    ),
}


@pytest.mark.parametrize("name", NOT_LEFTOVERS)
def test_repo_without_leftovers_is_not_blocked(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
    stripe_py: Path,  # noqa: F811
) -> None:
    spec_id, source, more = NOT_LEFTOVERS[name]
    python = openai_py if spec_id.startswith("openai") else stripe_py
    result = check(tmp_path, python, spec_id, {"app.py": source, **more})
    assert result.ok, [c for c in result.checks if not c.ok]


# ---------- the Guided Issue ----------
def run_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python: Path, spec_id: str, l1_ok: bool
) -> tuple[int, Path]:
    """The real CLI flow with environment prep, L1 and the Docker layers replaced."""
    source = LEFTOVERS["acreate" if spec_id == OPENAI_V1 else "async-client-kwarg"][1]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(source, encoding="utf-8")
    spec = load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]
    old = "0.28.1" if spec_id == OPENAI_V1 else "1.40.0"
    (repo / "requirements.txt").write_text(f"openai=={old}\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")

    tool = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    bad = ToolResult(tool="t", status=ToolStatus.FAIL, ok=False)
    req = repo / "requirements.txt"
    envs = Environments(python, python, old, "1.55.3", [], req, req)
    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)
    monkeypatch.setattr(
        cli,
        "run_l1",
        lambda *a: L1Result(ruff=tool, types=tool, legacy_symbols=tool if l1_ok else bad),
    )
    none = StaleMockDiagnosis(classification="NONE", explanation="-")
    l2 = L2Result(status="L2_PASS", base_tests=tool, patched_tests=tool, stale_mock=none)
    monkeypatch.setattr(cli, "run_l2", lambda *a: l2)
    monkeypatch.setattr(cli, "collect_recorded_requests", lambda *a: ([], []))
    args = ["run", "--repo", str(repo), "--specs", spec.spec_id, "--dry-run", "--full-verify"]
    outcome = CliRunner().invoke(cli.app, [*args, "--runs-dir", str(tmp_path / "runs")])
    (run_dir,) = (tmp_path / "runs").iterdir()
    return outcome.exit_code, run_dir


def test_leftover_is_listed_in_the_guided_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    openai_py: Path,  # noqa: F811
) -> None:
    code, run_dir = run_cli(tmp_path, monkeypatch, openai_py, MAX_TOKENS, l1_ok=True)
    assert code == 0
    assert not (run_dir / "pr_body.md").exists()
    issue = (run_dir / "issue_body.md").read_text(encoding="utf-8")
    assert "leftover:app.py:12" in issue and "max_tokens" in issue


def test_leftover_is_listed_even_when_l1_already_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    openai_py: Path,  # noqa: F811
) -> None:
    """L1 stops some leftovers before L3 runs; the user still needs to see where they are."""
    code, run_dir = run_cli(tmp_path, monkeypatch, openai_py, OPENAI_V1, l1_ok=False)
    assert code == 1
    assert not (run_dir / "pr_body.md").exists()
    issue = (run_dir / "issue_body.md").read_text(encoding="utf-8")
    assert "leftover:app.py" in issue and "acreate" in issue
