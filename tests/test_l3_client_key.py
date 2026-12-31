"""The patch may not add a client without a key when the original code sets the key itself."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchwright.schemas import PatchPlan
from patchwright.verify.l3 import L3Result, leftover_checks, run_l3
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


def check_with_simulated_keyless_client(
    tmp_path: Path, python: Path, sdk: str, layout: str, key: str = '"k"'
) -> tuple[L3Result, Path, PatchPlan]:
    """Build a synthetic keyless-client patch to test L3's fail-closed guard directly."""
    from patchwright.discovery import PythonAdapter
    from patchwright.patch import build_tier_a_patch_plan
    from patchwright.patch.diff_utils import unified_diff_git
    from patchwright.schemas import FilePatch, PatchRole

    spec_id, head, ask, assign = SDKS[sdk]
    orig = (
        layout.replace("IMPORT", head)
        .replace("ASK", ask)
        .replace("SDK", sdk)
        .replace("KEY", assign.format(key))
    )
    repo = tmp_path / "sim_repo"
    repo.mkdir()
    (repo / "app.py").write_text(orig, encoding="utf-8")
    spec = load_spec(spec_id)
    disc = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
    imp = (
        "from openai import OpenAI\n\nclient = OpenAI()\n"
        if sdk == "openai"
        else 'import os\nfrom stripe import StripeClient\n\nclient = StripeClient(api_key=os.environ.get("STRIPE_API_KEY", ""))\n'
    )
    patched = orig.replace(head, imp)
    if sdk == "openai":
        patched = patched.replace(
            'openai.ChatCompletion.create(model="gpt-4o", messages=q)',
            'client.chat.completions.create(model="gpt-4o", messages=q)',
        ).replace(assign.format(key), f"client = OpenAI(api_key={key})")
    else:
        patched = patched.replace(
            "stripe.Customer.create(email=q)",
            'client.v1.customers.create(params={"email": q})',
        ).replace(assign.format(key), f"client = StripeClient(api_key={key})")
    (repo / "app.py").write_text(patched, encoding="utf-8")
    sim_plan = plan.model_copy(
        update={
            "patches": [
                FilePatch(
                    file="app.py",
                    kind="libcst_transform",
                    rule_id="sim-keyless",
                    hunks=[unified_diff_git("app.py", orig, patched)],
                    role=PatchRole.CALL_SITE,
                    tier="A_deterministic",
                )
            ]
        }
    )
    return run_l3(spec=spec, plan=sim_plan, patched_repo=repo, target_python=python), repo, sim_plan


BELOW = "IMPORT\n\nASK\n\nKEY\n"
SETUP = "IMPORT\n\nASK\n\ndef setup():\n    KEY\n"
MAIN = 'IMPORT\n\nASK\n\nif __name__ == "__main__":\n    KEY\n    ask([])\n'


@pytest.mark.parametrize("key", ['"k"', 'os.environ.get("STRIPE_API_KEY", "")'], ids=["text", "env"])
def test_top_level_key_below_call_hoists_and_passes(
    key: str, sdk: str, tmp_path: Path, python: Path
) -> None:
    """Phase 4B.3: top-level key below a call is hoisted into the client declaration and passes L3."""
    result, repo, _ = check(tmp_path, python, sdk, f"import os\n{BELOW}", key)
    assert result.ok, [c for c in result.checks if not c.ok]
    assert "api_key=" in (repo / "app.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("layout", [SETUP, MAIN], ids=["setup", "main"])
def test_nested_key_below_outer_call_does_not_emit_keyless_client(
    layout: str, sdk: str, tmp_path: Path, python: Path
) -> None:
    """Phase 4B.3: setup()/main() key with outer call is skipped instead of emitting keyless client."""
    result, repo, _ = check(tmp_path, python, sdk, f"import os\n{layout}", '"k"')
    assert not result.ok
    assert "client = " not in (repo / "app.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("layout", [BELOW, SETUP, MAIN], ids=["top-level", "setup", "main"])
@pytest.mark.parametrize(
    "key", ['"k"', 'os.environ.get("STRIPE_API_KEY", "")'], ids=["text", "env"]
)
def test_key_set_below_the_call_fails(
    layout: str, key: str, sdk: str, tmp_path: Path, python: Path
) -> None:
    result, repo, _ = check_with_simulated_keyless_client(
        tmp_path, python, sdk, f"import os\n{layout}", key
    )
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
    _, repo, plan = check_with_simulated_keyless_client(tmp_path, python, sdk, SETUP)
    found = leftover_checks(load_spec(SDKS[sdk][0]), repo, plan=plan)
    assert [c.call_id.rsplit(":", 1)[0] for c in found] == ["client:app.py"]


def test_it_is_listed_in_the_guided_issue(
    sdk: str, tmp_path: Path, python: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from typer.testing import CliRunner

    from patchwright import cli
    from patchwright.schemas import StaleMockDiagnosis, ToolResult, ToolStatus
    from patchwright.verify.env_prep import Environments
    from patchwright.verify.l1_static import L1Result
    from patchwright.verify.l2 import L2Result
    from tests.test_phase2_e2e_o01_o05 import _git

    spec_id, head, ask, _ = SDKS[sdk]
    pin = {"openai": "openai==0.28.1", "stripe": "stripe==10.0.0"}[sdk]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(f"{head}\n\n{ask}\n", encoding="utf-8")
    (repo / "settings.py").write_text(
        f'{head}\nsetattr({sdk}, "api_key", "k")\n', encoding="utf-8"
    )
    requirements = repo / "requirements.txt"
    requirements.write_text(f"{pin}\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "base")

    ok = ToolResult(tool="t", status=ToolStatus.PASS, ok=True)
    none = StaleMockDiagnosis(classification="NONE", explanation="-")
    envs = Environments(python, python, "1", "2", [], requirements, requirements)
    monkeypatch.setattr(cli, "prepare_environments", lambda *a: envs)
    monkeypatch.setattr(cli, "run_l1", lambda *a: L1Result(ruff=ok, types=ok, legacy_symbols=ok))
    monkeypatch.setattr(
        cli,
        "run_l2",
        lambda *a: L2Result(status="L2_PASS", base_tests=ok, patched_tests=ok, stale_mock=none),
    )
    monkeypatch.setattr(cli, "collect_recorded_requests", lambda *a: ([], []))
    args = ["run", "--repo", str(repo), "--specs", spec_id, "--dry-run", "--full-verify"]
    outcome = CliRunner().invoke(cli.app, [*args, "--runs-dir", str(tmp_path / "runs")])
    assert outcome.exit_code == 0, outcome.output
    (run_dir,) = (tmp_path / "runs").iterdir()
    report = json.loads((run_dir / "verification_report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "FAIL_CLOSED"
    assert not (run_dir / "pr_body.md").exists()
    assert "client:app.py:" in (run_dir / "issue_body.md").read_text(encoding="utf-8")
