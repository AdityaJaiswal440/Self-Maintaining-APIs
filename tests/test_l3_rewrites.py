"""`r["x"]` may only become `r.x` where `r` is proven to be an SDK response."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.verify.l3 import L3Result, run_l3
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


def check_with_simulated_bad_rewrite(
    tmp_path: Path, python: Path, extra: str
) -> tuple[L3Result, str]:
    """Build valid Tier-A plan then inject an unguarded dict->attr rewrite to exercise L3 directly."""
    from patchwright.patch.diff_utils import unified_diff_git
    from patchwright.schemas import FilePatch, PatchRole

    source = HEAD + extra
    repo, plan = migrated_repo(tmp_path, OPENAI_V1, {"app.py": source})
    current = (repo / "app.py").read_text(encoding="utf-8")
    bad = current
    for key in ("id", "name", "choices", "usage"):
        bad = bad.replace(f'["{key}"]', f".{key}").replace(f"['{key}']", f".{key}")
    if bad == current:
        return run_l3(spec=load_spec(OPENAI_V1), plan=plan, patched_repo=repo, target_python=python), bad
    (repo / "app.py").write_text(bad, encoding="utf-8")
    new_hunk = unified_diff_git("app.py", source, bad)
    patched_plan = plan.model_copy(
        update={
            "patches": [
                FilePatch(
                    file="app.py",
                    kind="libcst_transform",
                    rule_id="oa-bad-rewrite",
                    hunks=[new_hunk],
                    role=PatchRole.CALL_SITE,
                    tier="A_deterministic",
                )
            ]
        }
    )
    result = run_l3(
        spec=load_spec(OPENAI_V1), plan=patched_plan, patched_repo=repo, target_python=python
    )
    return result, bad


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
    # Fixed Tier-A engine never emits an unproven dict->attr rewrite on non-responses or nested dicts.
    fixed_root = tmp_path / "fixed"
    fixed_root.mkdir()
    fixed_res, _fixed_text = check(fixed_root, openai_py, body)
    assert not rewrites(fixed_res), [c for c in fixed_res.checks if not c.ok]

    # L3 guard still fails closed if any rewriter/Tier-B patch wrongly turns r["k"] into r.k.
    bad_root = tmp_path / "bad"
    bad_root.mkdir()
    result, text = check_with_simulated_bad_rewrite(bad_root, openai_py, body)
    assert "r.id" in text or ".name" in text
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


# ---------- a variable that is only ever None or the response ----------
LOOP = (
    "def other(q, x, errors):\n    r = None\n    for _ in range(3):\n"
    f"        try:\n            r = {CREATE}\n            break\n"
    "        except openai.error.RateLimitError:\n            pass\n"
)
READ = '    return r["choices"][0]["message"]["content"]\n'


def guarded(handler: str) -> str:
    return f'    try:\n        return r["id"]\n    except {handler}:\n        return None\n'


NONE_OR_RESPONSE = {
    "retry-loop": LOOP + READ,
    "retry-loop-read-inside": f"def other(q):\n    r = None\n    while r is None:\n        r = {CREATE}\n        print(r['id'])\n",
    "one-branch": f"def other(q, x):\n    r = None\n    if x:\n        r = {CREATE}\n{READ}",
    "two-calls": f"def other(q, x):\n    r = None\n    if x:\n        r = {CREATE}\n    else:\n        r = {CREATE}\n{READ}",
    "set-back-to-none": LOOP + "    if x:\n        r = None\n" + READ,
    "read-in-a-comprehension": LOOP + '    return [r["choices"][i]["text"] for i in x]\n',
    "try-that-catches-something-else": LOOP + guarded("ValueError"),
    "try-that-catches-an-sdk-error": LOOP + guarded("openai.error.RateLimitError"),
    "read-in-the-handler": LOOP
    + '    try:\n        x()\n    except KeyError:\n        return r["id"]\n',
}


@pytest.mark.parametrize("name", NONE_OR_RESPONSE)
def test_none_or_a_planned_response_counts_as_proven(
    name: str,
    tmp_path: Path,
    openai_py: Path,  # noqa: F811
) -> None:
    result, _ = check(tmp_path, openai_py, NONE_OR_RESPONSE[name])
    assert result.ok, [c for c in result.checks if not c.ok]


STILL_BLOCKED = {
    "something-else-assigned": LOOP + "    if x:\n        r = x\n" + READ,
    "dict-default": LOOP.replace("r = None", 'r = {"choices": []}') + READ,
    "false-default": LOOP.replace("r = None", "r = False") + READ,
    "parameter-with-default-none": LOOP.replace("(q, x, errors)", "(q, x, errors, r=None)") + READ,
    "augmented": LOOP + "    r += x\n" + READ,
    "unpacked": LOOP + "    if x:\n        r, x = x\n" + READ,
    "loop-target": LOOP + "    for r in x:\n        pass\n" + READ,
    "deleted": LOOP + "    if x:\n        del r\n" + READ,
    "only-none": 'def other(q):\n    r = None\n    return r["id"]\n',
    "changed-by-nested-function": LOOP
    + "\n    def change():\n        nonlocal r\n        r = None\n\n    change()\n"
    + READ,
    "changed-by-nested-function-before-the-call": "def other(q, x):\n    def change():\n"
    f"        nonlocal r\n        r = x\n\n    r = {CREATE}\n    change()\n{READ}",
    "read-in-another-scope": LOOP + '\n    def read():\n        return r["id"]\n\n    return read\n',
    "global": "r = None\n\n\n" + LOOP.replace("    r = None\n", "    global r\n    r = None\n") + READ,
    "call-that-is-not-planned": "def other(q, x, client: openai.OpenAI):\n    r = None\n    if x:\n"
    '        r = client.chat.completions.create(model="gpt-4o", messages=q)\n' + READ,
    "suppressed": LOOP
    + "    import contextlib\n    with contextlib.suppress(TypeError):\n    "
    + READ,
    "streaming-loop": 'def other(q):\n    for r in openai.ChatCompletion.create(model="gpt-4o", '
    'messages=q, stream=True):\n        print(r["choices"][0]["delta"])\n',
    **{
        f"try-{handler}": LOOP + guarded(handler)
        for handler in (
            "TypeError", "KeyError", "AttributeError", "(ValueError, KeyError)", "LookupError",
            "Exception", "BaseException", "KeyError as e", "errors",
        )
    },
    "try-bare": LOOP + guarded("Exception").replace("except Exception:", "except:"),
    "try-further-out": LOOP
    + '    try:\n        if x:\n            return r["id"]\n    except KeyError:\n        return None\n',
}  # fmt: skip


@pytest.mark.parametrize("name", STILL_BLOCKED)
def test_anything_less_certain_stays_blocked(name: str, tmp_path: Path, openai_py: Path) -> None:  # noqa: F811
    result, _ = check_with_simulated_bad_rewrite(tmp_path, openai_py, STILL_BLOCKED[name])
    assert not result.ok
    assert rewrites(result), result.checks
