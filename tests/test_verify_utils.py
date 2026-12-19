import subprocess
from pathlib import Path

import pytest

from patchwright.verify import utils
from verify_fixtures import make_spec


def fake_uv(monkeypatch: pytest.MonkeyPatch, target_version: str = "1.50.0") -> list[list[str]]:
    """Stand in for uv and the venv interpreters."""
    commands: list[list[str]] = []

    def run(command, **kwargs):
        commands.append(command)
        out = ""
        if command[1:3] == ["pip", "freeze"]:
            out = "openai==0.28.1\nrequests==2.31.0\n"
        elif command[1:2] == ["-I"]:
            out = target_version if "target-venv" in command[0] else "0.28.1"
        return subprocess.CompletedProcess(command, 0, out, "")

    monkeypatch.setattr(utils.subprocess, "run", run)
    return commands


def make_dirs(tmp_path: Path, requirements: str) -> tuple[Path, Path]:
    repo, run_dir = tmp_path / "repo", tmp_path / "run"
    repo.mkdir()
    run_dir.mkdir()
    (repo / "requirements.txt").write_text(requirements)
    return repo, run_dir


def test_target_upgrades_only_the_sdk(tmp_path, monkeypatch):
    commands = fake_uv(monkeypatch)
    repo, run_dir = make_dirs(tmp_path, "openai==0.28.1\n")
    envs = utils.prepare_environments(repo, run_dir, make_spec())
    wanted = (run_dir / "target-requirements.in").read_text().split()
    assert wanted == ["requests", "openai>=1.0.0"]
    assert (run_dir / "target-requirements.txt").read_text() == "requests==2.31.0\n"
    compile_command = next(c for c in commands if c[1:3] == ["pip", "compile"])
    assert compile_command[compile_command.index("--upgrade-package") + 1] == "openai"
    assert (envs.base_sdk_resolved, envs.target_sdk_resolved) == ("0.28.1", "1.50.0")
    assert "requests" in envs.warnings[0]


def test_target_version_outside_range_fails(tmp_path, monkeypatch):
    fake_uv(monkeypatch, target_version="0.29.0")
    repo, run_dir = make_dirs(tmp_path, "openai==0.28.1\n")
    with pytest.raises(utils.EnvPrepError, match="Target"):
        utils.prepare_environments(repo, run_dir, make_spec())


def test_command_failure_is_raised_and_logged(tmp_path, monkeypatch):
    monkeypatch.setattr(
        utils.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 1, "", "no wheel")
    )
    with pytest.raises(utils.EnvPrepError, match="no wheel"):
        utils.run_command(["uv", "venv"], tmp_path, tmp_path / "install.log")
    assert "no wheel" in (tmp_path / "install.log").read_text()


@pytest.mark.parametrize("line", ["openai", "openai>=0.28", "openai==0.*", "-e .", "-r other.txt"])
def test_unpinned_requirements_are_rejected(tmp_path, line):
    repo, run_dir = make_dirs(tmp_path, line + "\n")
    with pytest.raises(utils.EnvPrepError):
        utils.base_requirements(repo, run_dir, run_dir / "log")


def test_pip_compile_style_requirements_are_accepted(tmp_path):
    text = "--index-url https://example.invalid/simple\nopenai==0.28.1 \\\n    --hash=sha256:ab\n"
    repo, run_dir = make_dirs(tmp_path, text)
    assert utils.base_requirements(repo, run_dir, run_dir / "log") == repo / "requirements.txt"


def test_unsupported_lockfile_is_not_ignored(tmp_path):
    repo, run_dir = make_dirs(tmp_path, "openai==0.28.1\n")
    (repo / "poetry.lock").write_text("")
    with pytest.raises(utils.EnvPrepError, match="poetry.lock"):
        utils.base_requirements(repo, run_dir, run_dir / "log")
