import sys
from pathlib import Path

import pytest

from patchwright.verify import l1_static as l1
from tests.verify_fixtures import make_spec

RULES = make_spec().deterministic_codemod_rule


def write(repo: Path, name: str, text: str) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")


def test_new_findings_ignore_line_numbers_and_count_duplicates() -> None:
    old = l1.Finding("a.py", "F401", "unused", 1)
    moved = old._replace(line=9)
    assert l1.new_findings([old], [moved]) == []
    assert l1.new_findings([old], [moved, old]) == [old]


def test_paths_are_normalized_across_worktrees(tmp_path: Path) -> None:
    findings = [
        l1.make_finding(
            tmp_path / side, None, str(tmp_path / side / "a.py"), "E", f"in {tmp_path / side}/x", 1
        )
        for side in ("base", "patched")
    ]
    assert findings[0] == findings[1]


def test_ruff_reports_only_new_findings_and_never_fixes(tmp_path: Path) -> None:
    base, patched = tmp_path / "base", tmp_path / "patched"
    for repo in (base, patched):
        write(repo, "pyproject.toml", "[tool.ruff]\nfix = true\n")
    write(base, "a.py", "import os\n")
    write(patched, "a.py", "import os\nimport sys\n")
    result = l1.check_ruff(base, patched, ["a.py"])
    assert (result.ok, result.new_errors) == (False, 1)
    assert "sys" in result.summary
    assert (patched / "a.py").read_text() == "import os\nimport sys\n"


def test_import_order_is_not_a_finding(tmp_path: Path) -> None:
    """The patch engine adds its import next to the old one, wherever that is."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    for repo in (base, patched):
        write(repo, "ruff.toml", 'lint.select = ["F", "I"]\n')
        write(repo, "config.py", "")
    use = "print(config, sdk)\n"
    write(base, "a.py", f"import sdk\n\nimport config\n\n{use}")
    write(patched, "a.py", f"import config\nfrom sdk import Client\nimport sdk\n\n{use}")
    result = l1.check_ruff(base, patched, ["a.py"])
    assert result.summary == "a.py:2 F401 `sdk.Client` imported but unused"


def test_repo_modules_cannot_shadow_checkers(tmp_path: Path) -> None:
    write(tmp_path, "ruff.py", "open('executed', 'w')\n")
    write(tmp_path, "a.py", "x = 1\n")
    assert l1.ruff_findings(tmp_path, ["a.py"]) == []
    assert not (tmp_path / "executed").exists()


def test_direct_importers(tmp_path: Path) -> None:
    write(tmp_path, "src/pkg/__init__.py", "")
    write(tmp_path, "src/pkg/chat.py", "")
    write(tmp_path, "src/pkg/a.py", "from .chat import ask\n")
    write(tmp_path, "src/pkg/b.py", "from pkg import chat\n")
    write(tmp_path, "c.py", "import pkg.chat\n")
    write(tmp_path, "d.py", "import other\n")
    write(tmp_path, ".venv/e.py", "import pkg.chat\n")
    assert l1.direct_importers(tmp_path, ["src/pkg/chat.py"]) == {
        "c.py",
        "src/pkg/a.py",
        "src/pkg/b.py",
    }


def test_deep_relative_import_does_not_slice_negatively(tmp_path: Path) -> None:
    write(tmp_path, "mod.py", "from ....outside import something\n")
    tree = l1.parse(tmp_path / "mod.py")
    assert tree is not None
    assert "outside" in l1.imported_modules(tree, "mod.py")


def test_legacy_symbols_follow_aliases_and_mock_targets_without_docstring_noise(
    tmp_path: Path,
) -> None:
    write(tmp_path, "a.py", "import openai as ai\nai.ChatCompletion.create()\n")
    write(
        tmp_path, "b.py", 'from unittest.mock import patch\npatch("openai.ChatCompletion.create")\n'
    )
    write(
        tmp_path,
        "c.py",
        '"""Migrated from openai.ChatCompletion.create."""\n'
        "# openai.ChatCompletion.create\n"
        'msg = "Legacy openai.ChatCompletion.create was replaced"\n'
        "client.chat.completions.create()\n",
    )
    found = l1.legacy_symbol_findings(tmp_path, RULES, ["a.py", "c.py"])
    assert [f.file for f in found] == ["a.py", "b.py"]


def test_config_difference_fails_closed(tmp_path: Path) -> None:
    base, patched = tmp_path / "base", tmp_path / "patched"
    write(base, "a.py", "")
    write(patched, "a.py", "")
    write(patched, "ruff.toml", 'ignore = ["F401"]\n')
    result = l1.run_l1(base, patched, ["a.py"], RULES, Path("python"), Path("python"))
    assert not result.ruff.ok and not result.types.ok


def test_types_use_matching_interpreters_and_fall_back_to_mypy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "base", "a.py", "")
    write(tmp_path / "patched", "a.py", "")
    calls: list[tuple[str, str]] = []

    def no_pyright(*args: object) -> list[l1.Finding]:
        raise l1.ToolError("no node")

    monkeypatch.setattr(l1, "pyright_findings", no_pyright)
    monkeypatch.setattr(
        l1,
        "mypy_findings",
        lambda repo, files, python: calls.append((repo.name, python.name)) or [],
    )
    result = l1.check_types(
        tmp_path / "base", tmp_path / "patched", ["a.py"], Path("bpy"), Path("tpy")
    )
    assert result.tool == "mypy" and result.ok
    assert calls == [("base", "bpy"), ("patched", "tpy")]


def test_line_numbers_inside_messages_are_ignored() -> None:
    old = l1.Finding("a.py", "F811", "Redefinition of unused `os` from line 1", 2)
    moved = old._replace(message="Redefinition of unused `os` from line 3", line=4)
    assert l1.new_findings([old], [moved]) == []


def test_files_excluded_from_pyright_are_not_a_pass(tmp_path: Path) -> None:
    write(tmp_path, "pyproject.toml", '[tool.pyright]\nexclude = ["a.py"]\n')
    write(tmp_path, "a.py", 'x: int = "bad"\n')
    with pytest.raises(l1.ToolError, match="0 of 1"):
        l1.pyright_findings(tmp_path, ["a.py"], Path(sys.executable))


def test_files_excluded_from_ruff_are_still_checked(tmp_path: Path) -> None:
    write(tmp_path, "ruff.toml", 'force-exclude = true\nexclude = ["a.py"]\n')
    write(tmp_path, "a.py", "import os\n")
    assert [f.code for f in l1.ruff_findings(tmp_path, ["a.py"])] == ["F401"]


def test_config_scan_covers_nested_and_malformed_files(tmp_path: Path) -> None:
    write(tmp_path, "sub/ruff.toml", "")
    write(tmp_path, "pyproject.toml", "[bad")
    assert l1.tool_config(tmp_path) == {"pyproject.toml": "[bad", "sub/ruff.toml": b""}


def test_dangling_symlinks_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "dead.py").symlink_to("nowhere")
    assert l1.python_files(tmp_path) == []


def test_type_check_fails_when_no_checker_can_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for side in ("base", "patched"):
        write(tmp_path / side, "pyproject.toml", '[tool.pyright]\nexclude = ["a.py"]\n')
        write(tmp_path / side, "a.py", "x = 1\n")
    monkeypatch.setattr(
        l1.importlib.util, "find_spec", lambda name: None if name == "mypy" else True
    )
    python = Path(sys.executable)
    result = l1.check_types(tmp_path / "base", tmp_path / "patched", ["a.py"], python, python)
    assert not result.ok
    assert "0 of 1" in result.summary and "mypy is not installed" in result.summary
