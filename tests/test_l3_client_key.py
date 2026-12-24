"""The patch may not add a client without a key when the original code sets the key itself."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.schemas import PatchPlan
from patchwright.verify.l3_contract import L3Result, leftover_checks, run_l3
from tests.test_cli_l3_inputs import APPS, full_verify
from tests.test_l3_hardening import (
    OPENAI_V1,
    STRIPE_CLIENT,
    load_spec,
    migrated_repo,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)

SDKS = {
    "openai": (
        OPENAI_V1,
        "import openai\n",
        ("def ask(q):\n"
        '    return openai.ChatCompletion.create(model="gpt-4o", messages=q)\n'),
        "openai.api_key = {}",
    ),
    "stripe": (
        STRIPE_CLIENT,
        "import stripe\n",
        "def ask(q):\n    return stripe.Customer.create(email=q)\n",
        "stripe.api_key = {}",
    ),
}  # fmt: skip


@pytest.fixture(params=SDKS)
def sdk(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def python(sdk: str, openai_py: Path, stripe_py: Path) -> Path:  # noqa: F811
    return openai_py if sdk == "openai" else stripe_py


def check(
    tmp_path: Path, python: Path, sdk: str, layout: str, key: str = '"k"', **other: str
) -> tuple[L3Result, Path, PatchPlan]:
    """Migrate `layout`, in which IMPORT, ASK and KEY stand for this SDK's code."""
    spec_id, head, ask, assign = SDKS[sdk]

    def fill(text: str) -> str:
        text = text.replace("IMPORT", head).replace("ASK", ask).replace("SDK", sdk)
        return text.replace("KEY", assign.format(key))

    files = {"app.py": fill(layout), **{f"{name}.py": fill(text) for name, text in other.items()}}
    repo, plan = migrated_repo(tmp_path, spec_id, files)
    result = run_l3(spec=load_spec(spec_id), plan=plan, patched_repo=repo, target_python=python)
    return result, repo, plan


def keyless(result: L3Result, repo: Path) -> list[str]:
    """Source lines that are listed because a client is created there without the key."""
    found = [c for c in result.checks if "without the key" in c.detail]
    assert all(not c.ok and c.call_id.startswith("client:app.py:") for c in found)
    lines = (repo / "app.py").read_text(encoding="utf-8").splitlines()
    return [lines[int(c.call_id.rsplit(":", 1)[1]) - 1] for c in found]


BELOW = "IMPORT\n\nASK\n\nKEY\n"
SETUP = "IMPORT\n\nASK\n\ndef setup():\n    KEY\n"
MAIN = 'IMPORT\n\nASK\n\nif __name__ == "__main__":\n    KEY\n    ask([])\n'


@pytest.mark.parametrize("layout", [BELOW, SETUP, MAIN], ids=["top-level", "setup", "main"])
@pytest.mark.parametrize(
    "key", ['"k"', 'os.environ.get("STRIPE_API_KEY", "")'], ids=["text", "env"]
)
def test_key_set_below_the_call_fails(
    layout: str, key: str, sdk: str, tmp_path: Path, python: Path
) -> None:
    result, repo, _ = check(tmp_path, python, sdk, f"import os\n{layout}", key)
    assert not result.ok
    (line,) = keyless(result, repo)
    assert line.startswith("client = ")  # the added one, not the one that replaced the key


@pytest.mark.parametrize(
    "settings",
    [
        'import SDK\n\nsetattr(SDK, "api_key", "k")\n',
        'import SDK\n\n\ndef setup(name):\n    setattr(SDK, name, "k")\n',
        'import SDK as lib\n\nlib.api_key: str = "k"\n',
        'from app import SDK\n\nSDK.api_key = "k"\n',
    ],
    ids=["setattr", "setattr-unknown-name", "annotated-alias", "imported-from-app"],
)
def test_key_set_in_another_file_fails(
    settings: str, sdk: str, tmp_path: Path, python: Path
) -> None:
    result, repo, plan = check(tmp_path, python, sdk, "IMPORT\n\nASK", settings=settings)
    assert plan.call_ids, "the engine must not have skipped the call"
    assert not result.ok
    assert len(keyless(result, repo)) == 1


@pytest.mark.parametrize("settings", ["IMPORT\nKEY\n", "def setup(SDK):\n    KEY\n"])
def test_plain_key_in_another_file_fails(
    settings: str, sdk: str, tmp_path: Path, python: Path
) -> None:
    """The engine already leaves these calls alone, so there is no added client to list."""
    result, repo, _ = check(tmp_path, python, sdk, "IMPORT\n\nASK", settings=settings)
    assert not result.ok
    assert "client = " not in (repo / "app.py").read_text(encoding="utf-8")


EXISTING = {
    "openai": "from openai import OpenAI\n\nclient = OpenAI()\n",
    "stripe": 'import os\n\nfrom stripe import StripeClient\n\nclient = StripeClient(os.environ["K"])\n',
}


@pytest.mark.parametrize(
    "layout",
    [
        "IMPORT\nKEY\n\n\nASK",
        'import os\nIMPORT\nSDK.api_key = os.environ["TOKEN"]\n\n\nASK',
        "IMPORT\n\nASK",
    ],
    ids=["key-above-the-call", "key-from-the-environment-above-the-call", "never-set-in-code"],
)
def test_good_layouts_pass(layout: str, sdk: str, tmp_path: Path, python: Path) -> None:
    result, _, _ = check(tmp_path, python, sdk, layout)
    assert result.ok, [c for c in result.checks if not c.ok]


def test_client_that_existed_before_the_patch_passes(
    sdk: str, tmp_path: Path, python: Path
) -> None:
    settings = 'import SDK\n\nsetattr(SDK, "api_key", "k")\n'  # would block an added client
    layout = f"IMPORT{EXISTING[sdk]}\n\nASK"
    result, repo, _ = check(tmp_path, python, sdk, layout, settings=settings)
    assert (repo / "app.py").read_text(encoding="utf-8").count("client = ") == 1
    assert result.ok, [c for c in result.checks if not c.ok]


def test_key_set_only_in_test_code_passes(sdk: str, tmp_path: Path, python: Path) -> None:
    fixture = 'import SDK\n\nsetattr(SDK, "api_key", "k")\n'
    result, _, _ = check(tmp_path, python, sdk, "IMPORT\n\nASK", test_app=fixture)
    assert result.ok, [c for c in result.checks if not c.ok]


def test_it_is_found_without_l3_for_when_l1_already_failed(
    sdk: str, tmp_path: Path, python: Path
) -> None:
    _, repo, plan = check(tmp_path, python, sdk, SETUP)
    found = leftover_checks(load_spec(SDKS[sdk][0]), repo, plan=plan)
    assert [c.call_id.rsplit(":", 1)[0] for c in found] == ["client:app.py"]


def test_it_is_listed_in_the_guided_issue(
    sdk: str, tmp_path: Path, python: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_id, head, ask, assign = SDKS[sdk]
    pin = {"openai": "openai==0.28.1", "stripe": "stripe==10.0.0"}[sdk]
    monkeypatch.setitem(APPS, spec_id, (pin, f"{head}\n\n{ask}\n\n{assign.format(repr('k'))}\n"))
    outcome = full_verify(tmp_path, monkeypatch, python, spec_id, lambda *a: ([], []))
    assert outcome.report["verdict"] == "FAIL_CLOSED"
    assert not (outcome.run_dir / "pr_body.md").exists()
    assert "client:app.py:" in (outcome.run_dir / "issue_body.md").read_text(encoding="utf-8")
