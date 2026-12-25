"""The real L1, with real pyright and both real SDKs, on code the engine migrated to OpenAI v1."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from patchwright.verify.l1_static import L1Result, pyright_findings, run_l1
from tests.test_l3_hardening import (
    DEV,
    OPENAI_V1,
    edit,
    load_spec,
    migrate,
    openai_py,  # noqa: F401 - fixture
    stripe_py,  # noqa: F401 - fixture
)

HEAD = 'import openai\n\nopenai.api_key = "k"\n\n\n'
CREATE = 'openai.ChatCompletion.create(model="gpt-4o", messages={})'
CALL = CREATE.format('[{"role": "user", "content": q}]')
PATTERNS = {
    "content.strip()": (
        f"def ask(q: str) -> str:\n    r = {CALL}\n"
        '    return r["choices"][0]["message"]["content"].strip()\n'
    ),
    "usage.total_tokens": (
        f'def ask(q: str) -> int:\n    r = {CALL}\n    return r["usage"]["total_tokens"]\n'
    ),
    "messages in a variable": (
        'def ask(q: str):\n    messages = [{"role": "user", "content": q}]\n'
        f'    r = {CREATE.format("messages")}\n    return r["choices"][0]["message"]["content"]\n'
    ),
    "retry loop starting with None": (
        "def ask(q: str):\n    r = None\n    for _ in range(3):\n        try:\n"
        f"            r = {CALL}\n            break\n        except Exception:\n"
        '            continue\n    return r["choices"][0]["message"]["content"]\n'
    ),
    "content passed on as text": (
        "def save(text: str) -> None:\n    print(text)\n\n\n"
        f'def ask(q: str):\n    r = {CALL}\n    save(r["choices"][0]["message"]["content"])\n'
    ),
    "answer added to the messages": (
        'def ask(q: str):\n    messages = [{"role": "user", "content": q}]\n'
        f'    r = {CREATE.format("messages")}\n    answer = r["choices"][0]["message"]\n'
        f"    messages.append(answer)\n    return {CREATE.format('messages + [answer]')}\n"
    ),
    "content returned as text": (
        f'def ask(q: str) -> str:\n    r = {CALL}\n    return r["choices"][0]["message"]["content"]\n'
    ),
    "dict built from the content": (
        f"def ask(q: str) -> dict[str, str]:\n    r = {CALL}\n"
        '    return {"answer": r["choices"][0]["message"]["content"]}\n'
    ),
    "history returned with the answer": (
        f'def ask(q: str) -> list[dict[str, str]]:\n    r = {CALL}\n'
        '    return [{"role": "user", "content": q}, r["choices"][0]["message"]]\n'
    ),
}
# A Flask view or a pydantic field typed `dict` fails at runtime when it gets an SDK object.
RESPONSE_AS_A_DICT = {
    "response": "save(r)",
    "message": 'save(r["choices"][0]["message"])',
    "usage": 'save(r["usage"])',
    "view returning an error or the response": "route(view)",
}
# The same for a function with `-> dict`, for example a FastAPI route.
RETURNED_AS_A_DICT = {
    "response": "r",
    "message": 'r["choices"][0]["message"]',
    "usage": 'r["usage"]',
    "error or response": '{"error": "empty"} if not q else r',
}


@pytest.fixture(scope="session")
def old_openai_py(tmp_path_factory: pytest.TempPathFactory) -> Path:
    venv = tmp_path_factory.mktemp("l1-openai-old") / "venv"
    python = venv / "bin" / "python"
    subprocess.run(["uv", "venv", str(venv), "--python", sys.executable, "-q"], check=True)
    install = ["uv", "pip", "install", "--python", str(python), "-q"]
    subprocess.run([*install, "openai==0.28.1", "pytest==8.3.5"], check=True)
    return python


def l1_after_migration(
    base: Path, old: Path, new: Path, *edits: tuple[str, str, str]
) -> L1Result:
    """Migrate a copy of `base` with the real engine, change it if asked, and run the real L1."""
    spec = load_spec(OPENAI_V1)
    patched = base.parent / "patched"
    shutil.copytree(base, patched)
    plan = migrate(patched, spec)
    assert plan.patches
    for name, before, after in edits:
        edit(patched, name, before, after)
    changed = [patch.file for patch in plan.patches]
    return run_l1(base, patched, changed, spec.deterministic_codemod_rule, old, new)


def app(tmp_path: Path, body: str) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    (base / "app.py").write_text(HEAD + body, encoding="utf-8")
    return base


@pytest.mark.parametrize("name", PATTERNS)
def test_common_migrated_code_passes(
    name: str,
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    result = l1_after_migration(app(tmp_path, PATTERNS[name]), old_openai_py, openai_py)
    assert result.ok, result


@pytest.mark.parametrize("case_id", ["O05", "O07"])
def test_valid_dev_case_passes(
    case_id: str,
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    base = tmp_path / "base"
    shutil.copytree(DEV / case_id / "repo", base)
    result = l1_after_migration(base, old_openai_py, openai_py)
    assert result.ok, result


@pytest.mark.parametrize(
    ("before", "after", "rule"),
    [
        ("messages=messages", "messages=messages, bogus=1", "reportCallIssue"),
        ("chat.completions.create", "chat.completions.make", "reportAttributeAccessIssue"),
        ("r.choices[0]", 'r["choices"][0]', "reportIndexIssue"),
    ],
)
def test_real_mistakes_still_fail(
    before: str,
    after: str,
    rule: str,
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    base = app(tmp_path, PATTERNS["messages in a variable"])
    result = l1_after_migration(base, old_openai_py, openai_py, ("app.py", before, after))
    assert not result.types.ok
    assert rule in result.types.summary


@pytest.mark.parametrize("name", RESPONSE_AS_A_DICT)
def test_response_where_a_dict_is_needed_fails(
    name: str,
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    body = (
        "from collections.abc import Callable\n\n\ndef save(data: dict) -> None:\n    print(data)\n\n\n"
        "def route(view: Callable[[], dict]) -> None:\n    print(view())\n\n\n"
        f"def ask(q: str):\n    r = {CALL}\n\n    def view():\n        if not q:\n"
        f'            return {{"error": "empty"}}\n        return r\n\n    {RESPONSE_AS_A_DICT[name]}\n'
    )
    result = l1_after_migration(app(tmp_path, body), old_openai_py, openai_py)
    assert not result.types.ok
    assert result.types.summary.count("reportArgumentType") == 1, result.types.summary


@pytest.mark.parametrize("name", RETURNED_AS_A_DICT)
def test_response_returned_as_a_dict_fails(
    name: str,
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    body = f"def ask(q: str) -> dict:\n    r = {CALL}\n    return {RETURNED_AS_A_DICT[name]}\n"
    result = l1_after_migration(app(tmp_path, body), old_openai_py, openai_py)
    assert not result.types.ok
    assert result.types.summary.count("reportReturnType") == 1, result.types.summary


def test_type_check_skips_test_files_but_not_the_code_they_test(
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    """L2 runs the tests. Files that only import the changed module are still checked."""
    mistake = "import app\n\napp.gone()\n"
    base = app(tmp_path, PATTERNS["messages in a variable"] + "\n\ndef gone():\n    pass\n")
    names = ("test_app.py", "app_test.py", "conftest.py", "tests/helper.py", "user.py")
    for name in names:
        (base / name).parent.mkdir(exist_ok=True)
        (base / name).write_text(mistake, encoding="utf-8")
    rename = ("app.py", "def gone():", "def renamed():")
    result = l1_after_migration(base, old_openai_py, openai_py, rename)
    assert {line.split(":")[0] for line in result.types.summary.splitlines()} == {"user.py"}


def test_old_calls_in_every_file_that_uses_the_sdk_fail(
    tmp_path: Path,
    old_openai_py: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    """No rule covers `openai.Embedding`, and these files have nothing to do with the changed one."""
    search = "import openai\n\nopenai.Embedding.create(model='m', input='q')\n"
    base = app(tmp_path, PATTERNS["messages in a variable"])
    (base / "search.py").write_text(search, encoding="utf-8")
    (base / "errors.py").write_text("from openai.error import Timeout\n", encoding="utf-8")
    (base / "test_search.py").write_text(search, encoding="utf-8")
    result = l1_after_migration(base, old_openai_py, openai_py)
    found = {line.split(":")[0] for line in result.types.summary.splitlines()}
    assert found == {"search.py", "errors.py"}


def test_stripe_error_classes_are_not_a_finding(tmp_path: Path, stripe_py: Path) -> None:  # noqa: F811
    """`stripe.error` still works at runtime. Stripe only does not list it as a public name."""
    code = (
        "import stripe\n\n\ndef pay(amount: int):\n    try:\n"
        '        return stripe.PaymentIntent.create(amount=amount, currency="usd")\n'
        "    except stripe.error.CardError as error:\n        return error.user_message\n"
    )
    (tmp_path / "pay.py").write_text(code, encoding="utf-8")
    assert pyright_findings(tmp_path, ["pay.py"], stripe_py) == []
    check = [str(stripe_py), "-c", "import stripe; print(stripe.error.CardError)"]
    subprocess.run(check, check=True, capture_output=True)
