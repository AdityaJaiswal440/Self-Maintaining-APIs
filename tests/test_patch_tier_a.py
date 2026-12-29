"""Unit and golden tests for Tier-A LibCST transforms and proactive test sync."""

from pathlib import Path

from patchwright.discovery import PythonAdapter
from patchwright.patch import apply_proactive_test_sync, build_tier_a_patch_plan
from patchwright.registry import load_specs_from_registry
from patchwright.schemas import PatchRole


def _load_spec(spec_id: str):
    return load_specs_from_registry(Path("registry/index.json"), spec_ids=[spec_id])[0]


def _apply_hunk_preview(original: str, unified_diff: str) -> str:
    """Apply a clean single-file unified diff in memory to verify patched code."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # Extract rel path from --- a/...
        rel = unified_diff.splitlines()[0][6:]
        target = tmp / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(original, encoding="utf-8")
        proc = subprocess.run(
            ["git", "apply", "-"],
            input=unified_diff,
            cwd=tmp,
            text=True,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, f"git apply failed: {proc.stderr}"
        return target.read_text(encoding="utf-8")


def test_o01_preserves_docstrings_comments_and_formatting_golden(tmp_path: Path) -> None:
    spec = _load_spec("openai-v1-chat-completions")
    source = (
        '"""Module docstring must stay byte-identical."""\n\n'
        "import openai\n\n\n"
        "def unrelated_helper(x: int) -> int:\n"
        '    """Do not touch this helper."""\n'
        "    # WHY: keep exact comment\n"
        "    return x * 2\n\n\n"
        "def ask_bot(prompt: str) -> str:\n"
        '    """Call OpenAI chat."""\n'
        "    resp = openai.ChatCompletion.create(\n"
        '        model="gpt-4",\n'
        '        messages=[{"role": "user", "content": prompt}],\n'
        "    )\n"
        '    return resp["choices"][0]["message"]["content"]\n'
    )
    (tmp_path / "app.py").write_text(source, encoding="utf-8")

    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    assert len(plan.patches) == 1
    patched = _apply_hunk_preview(source, plan.patches[0].hunks[0])

    assert '"""Module docstring must stay byte-identical."""' in patched
    assert "    # WHY: keep exact comment\n    return x * 2" in patched
    assert "from openai import OpenAI" in patched
    assert "import openai\n" not in patched
    assert "client = OpenAI()" in patched
    assert "client.chat.completions.create(" in patched
    assert "return resp.choices[0].message.content" in patched


def test_o02_reuses_self_client_and_removes_unused_chatcompletion_import(tmp_path: Path) -> None:
    spec = _load_spec("openai-v1-chat-completions")
    source = (
        "from openai import ChatCompletion\n"
        "from openai import OpenAI as OAI\n\n"
        "class Bot:\n"
        "    def __init__(self) -> None:\n"
        "        self.client = OAI()\n\n"
        "    def run(self):\n"
        '        return ChatCompletion.create(model="gpt-4", messages=[])\n'
    )
    (tmp_path / "bot.py").write_text(source, encoding="utf-8")

    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    assert len(plan.patches) == 1
    patched = _apply_hunk_preview(source, plan.patches[0].hunks[0])

    assert "self.client.chat.completions.create(" in patched
    assert "client = OpenAI()" not in patched
    assert "ChatCompletion" not in patched


def test_o03_single_module_global_api_key_and_engine_kwarg(tmp_path: Path) -> None:
    spec = _load_spec("openai-v1-chat-completions")
    source = (
        "import os\n"
        "import openai\n\n"
        'openai.api_key = os.environ["OPENAI_API_KEY"]\n\n'
        "def run(prompt: str):\n"
        '    return openai.ChatCompletion.create(engine="gpt-4", messages=[{"role": "user", "content": prompt}])\n'
    )
    (tmp_path / "chat.py").write_text(source, encoding="utf-8")

    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    patched = _apply_hunk_preview(source, plan.patches[0].hunks[0])

    assert 'client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])' in patched
    assert 'client.chat.completions.create(model="gpt-4"' in patched
    assert "engine=" not in patched


def test_cross_module_global_api_key_suppresses_tier_a_insert(tmp_path: Path) -> None:
    spec = _load_spec("openai-v1-chat-completions")
    (tmp_path / "config.py").write_text(
        'import openai\nopenai.api_key = "sk-secret"\n', encoding="utf-8"
    )
    (tmp_path / "chat.py").write_text(
        'import openai\ndef ask():\n    return openai.ChatCompletion.create(model="gpt-4", messages=[])\n',
        encoding="utf-8",
    )

    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    # chat.py must NOT get a bare OpenAI() inserted when config.py holds global api_key
    assert all(p.file != "chat.py" for p in plan.patches)
    assert len(plan.skipped_call_ids) >= 1


def test_o04_rate_limit_error_and_o05_unrelated_dict_untouched(tmp_path: Path) -> None:
    spec = _load_spec("openai-v1-chat-completions")
    source = (
        "import openai\n"
        "from openai.error import RateLimitError\n\n"
        "def safe_call():\n"
        '    meta = {"choices": ["unrelated"]}\n'
        "    try:\n"
        '        resp = openai.ChatCompletion.create(model="gpt-4", messages=[])\n'
        '        return resp["choices"][0]["message"]["content"], meta["choices"][0]\n'
        "    except openai.error.RateLimitError:\n"
        "        raise RateLimitError('retry')\n"
    )
    (tmp_path / "err.py").write_text(source, encoding="utf-8")

    disc = PythonAdapter().discover(tmp_path, [spec])
    plan = build_tier_a_patch_plan(repo_root=tmp_path, spec=spec, discovery=disc)
    patched = _apply_hunk_preview(source, plan.patches[0].hunks[0])

    assert "from openai import " in patched
    assert "RateLimitError" in patched
    assert "openai.error" not in patched
    assert "except openai.RateLimitError:" in patched
    assert "resp.choices[0].message.content" in patched
    assert 'meta["choices"][0]' in patched


def test_max_tokens_and_model_retire_and_proactive_test_sync(tmp_path: Path) -> None:
    tok_spec = _load_spec("openai-max-completion-tokens")
    retire_spec = _load_spec("openai-model-retire-gpt-4-0613")
    v1_spec = _load_spec("openai-v1-chat-completions")

    app_src = (
        "from openai import OpenAI\n\n"
        "client = OpenAI()\n\n"
        "def go():\n"
        "    return client.chat.completions.create(model='gpt-4-0613', max_tokens=200, messages=[])\n"
    )
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    test_src = (
        "from unittest.mock import patch\n\n"
        '@patch("openai.ChatCompletion.create")\n'
        "def test_go(mock_create):\n"
        "    mock_create.assert_called_with(engine='gpt-4', messages=[])\n"
    )
    (tmp_path / "app.py").write_text(app_src, encoding="utf-8")
    (test_dir / "test_app.py").write_text(test_src, encoding="utf-8")

    # Apply max_completion_tokens
    disc1 = PythonAdapter().discover(tmp_path, [tok_spec])
    plan1 = build_tier_a_patch_plan(repo_root=tmp_path, spec=tok_spec, discovery=disc1)
    after_tok = _apply_hunk_preview(app_src, plan1.patches[0].hunks[0])
    assert "max_completion_tokens=200" in after_tok
    (tmp_path / "app.py").write_text(after_tok, encoding="utf-8")

    # Apply model_retire preserving single quotes
    disc2 = PythonAdapter().discover(tmp_path, [retire_spec])
    plan2 = build_tier_a_patch_plan(repo_root=tmp_path, spec=retire_spec, discovery=disc2)
    after_retire = _apply_hunk_preview(after_tok, plan2.patches[0].hunks[0])
    assert "model='gpt-4o'" in after_retire

    # Proactive test sync on v1_spec
    (tmp_path / "legacy.py").write_text(
        'import openai\ndef f():\n    return openai.ChatCompletion.create(engine="gpt-4", messages=[])\n',
        encoding="utf-8",
    )
    disc3 = PythonAdapter().discover(tmp_path, [v1_spec])
    plan3 = build_tier_a_patch_plan(repo_root=tmp_path, spec=v1_spec, discovery=disc3)
    synced = apply_proactive_test_sync(repo_root=tmp_path, spec=v1_spec, plan=plan3)
    test_patches = [p for p in synced.patches if p.role == PatchRole.TEST_MOCK]
    assert len(test_patches) == 1
    patched_test = _apply_hunk_preview(test_src, test_patches[0].hunks[0])
    assert '@patch("openai.resources.chat.completions.Completions.create")' in patched_test
    assert "mock_create.assert_called_with(model='gpt-4', messages=[])" in patched_test


def test_proactive_sync_handles_already_patched_test_file_and_dot_parent(tmp_path: Path) -> None:
    from patchwright.delivery import apply_patch_plan
    from patchwright.verify.l3.sites import build_line_map

    spec = _load_spec("stripe-paymentintent-source-rename")
    repo = tmp_path / ".hidden_parent" / "repo"
    repo.mkdir(parents=True)
    src = (
        "from unittest.mock import patch\n\n"
        "import stripe\n\n\n"
        "def test_both():\n"
        '    with patch("stripe.PaymentIntent.create") as mock_pi:\n'
        '        stripe.PaymentIntent.create(amount=1, currency="usd", source="tok")\n'
        '        mock_pi.assert_called_with(amount=1, currency="usd", source="tok")\n'
    )
    (repo / "test_pay.py").write_text(src, encoding="utf-8")

    disc = PythonAdapter().discover(repo, [spec])
    plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
    synced = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)

    assert len(synced.patches) == 1
    assert synced.patches[0].role == PatchRole.CALL_SITE
    modified = apply_patch_plan(repo, synced)
    assert modified == ["test_pay.py"]
    patched = (repo / "test_pay.py").read_text(encoding="utf-8")
    assert patched == src.replace('source="tok"', 'payment_method="tok"')
    assert build_line_map(synced.patches[0].hunks, patched) is not None


def test_engine_and_sync_preserve_crlf_and_missing_eof_newline(tmp_path: Path) -> None:
    from patchwright.delivery import apply_patch_plan
    from patchwright.verify.l3.sites import build_line_map

    spec = _load_spec("stripe-paymentintent-source-rename")
    base = (
        "from unittest.mock import patch\n\n"
        "import stripe\n\n\n"
        "def test_both():\n"
        '    with patch("stripe.PaymentIntent.create") as mock_pi:\n'
        '        stripe.PaymentIntent.create(amount=1, currency="usd", source="tok")\n'
        '        mock_pi.assert_called_with(amount=1, currency="usd", source="tok")\n'
    )
    for label, content in [
        ("crlf", base.replace("\n", "\r\n")),
        ("no_nl", base.rstrip("\n")),
        ("crlf_no_nl", base.rstrip("\n").replace("\n", "\r\n")),
    ]:
        repo = tmp_path / label
        repo.mkdir()
        (repo / "test_pay.py").write_bytes(content.encode("utf-8"))
        disc = PythonAdapter().discover(repo, [spec])
        plan = build_tier_a_patch_plan(repo_root=repo, spec=spec, discovery=disc)
        synced = apply_proactive_test_sync(repo_root=repo, spec=spec, plan=plan)
        apply_patch_plan(repo, synced)
        patched_bytes = (repo / "test_pay.py").read_bytes()
        expected = content.replace('source="tok"', 'payment_method="tok"').encode("utf-8")
        assert patched_bytes == expected, label
        assert build_line_map(synced.patches[0].hunks, patched_bytes.decode("utf-8")) is not None
