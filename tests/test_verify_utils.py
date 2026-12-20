import json
import subprocess
from pathlib import Path

import pytest

from patchwright.verify import env_prep as utils
from tests.verify_fixtures import make_spec


def fake_uv(monkeypatch: pytest.MonkeyPatch, target_version: str = "1.50.0") -> list[list[str]]:
    """Stand in for uv and the venv interpreters."""
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        out = ""
        if command[1:3] == ["pip", "freeze"]:
            out = "openai==0.28.1\nrequests==2.31.0\n"
        elif command[1:2] == ["-I"]:
            out = target_version if "target-venv" in command[0] else "0.28.1"
        return subprocess.CompletedProcess(command, 0, out, "")

    monkeypatch.setattr(utils.subprocess, "run", run)
    return commands


def make_dirs(tmp_path: Path, requirements: str | None = None) -> tuple[Path, Path]:
    repo, run_dir = tmp_path / "repo", tmp_path / "run"
    repo.mkdir(parents=True)
    run_dir.mkdir(parents=True)
    if requirements is not None:
        (repo / "requirements.txt").write_text(requirements, encoding="utf-8")
    return repo, run_dir


def test_target_upgrades_only_the_sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_target_version_outside_range_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_uv(monkeypatch, target_version="0.29.0")
    repo, run_dir = make_dirs(tmp_path, "openai==0.28.1\n")
    with pytest.raises(utils.EnvPrepError, match="Target"):
        utils.prepare_environments(repo, run_dir, make_spec())


def test_command_failure_is_raised_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        utils.subprocess,
        "run",
        lambda c, **k: subprocess.CompletedProcess(c, 1, "", "no wheel"),
    )
    with pytest.raises(utils.EnvPrepError, match="no wheel"):
        utils.run_command(["uv", "venv"], tmp_path, tmp_path / "install.log")
    assert "no wheel" in (tmp_path / "install.log").read_text()


@pytest.mark.parametrize("line", ["openai", "openai>=0.28", "openai==0.*", "-e ."])
def test_unpinned_requirements_are_rejected(tmp_path: Path, line: str) -> None:
    repo, run_dir = make_dirs(tmp_path, line + "\n")
    with pytest.raises(utils.EnvPrepError):
        utils.base_requirements(repo, run_dir, run_dir / "log")


def test_recursive_pinned_requirements_are_supported(tmp_path: Path) -> None:
    repo, run_dir = make_dirs(tmp_path, "-r base.txt\n")
    (repo / "base.txt").write_text("openai==0.28.1\nrequests==2.31.0\n", encoding="utf-8")
    out = utils.base_requirements(repo, run_dir, run_dir / "log")
    assert out.read_text() == "openai==0.28.1\nrequests==2.31.0\n"


def test_pip_compile_style_requirements_are_accepted(tmp_path: Path) -> None:
    text = "--index-url https://example.invalid/simple\nopenai==0.28.1 \\\n    --hash=sha256:ab\n"
    repo, run_dir = make_dirs(tmp_path, text)
    assert utils.base_requirements(repo, run_dir, run_dir / "log") == repo / "requirements.txt"


def test_poetry_lock_and_pipfile_lock_exported_cleanly(tmp_path: Path) -> None:
    repo1, run1 = make_dirs(tmp_path / "p1")
    (repo1 / "poetry.lock").write_text(
        '[[package]]\nname = "openai"\nversion = "0.28.1"\n', encoding="utf-8"
    )
    out1 = utils.base_requirements(repo1, run1, run1 / "log")
    assert "openai==0.28.1" in out1.read_text()

    repo2, run2 = make_dirs(tmp_path / "p2")
    (repo2 / "Pipfile.lock").write_text(
        json.dumps({"default": {"openai": {"version": "==0.28.1"}}, "develop": {}}),
        encoding="utf-8",
    )
    out2 = utils.base_requirements(repo2, run2, run2 / "log")
    assert "openai==0.28.1" in out2.read_text()


def test_corrupt_or_unsupported_lockfile_is_rejected(tmp_path: Path) -> None:
    repo1, run1 = make_dirs(tmp_path / "bad_poetry", "openai==0.28.1\n")
    (repo1 / "poetry.lock").write_text("", encoding="utf-8")
    with pytest.raises(utils.EnvPrepError, match="poetry.lock"):
        utils.base_requirements(repo1, run1, run1 / "log")

    repo2, run2 = make_dirs(tmp_path / "pdm", "openai==0.28.1\n")
    (repo2 / "pdm.lock").write_text("", encoding="utf-8")
    with pytest.raises(utils.EnvPrepError, match="pdm.lock"):
        utils.base_requirements(repo2, run2, run2 / "log")


def fake_linux_install(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> list[tuple[list[str], object]]:
    """Stand in for uv, which unpacks Linux wheels into the --target directory."""
    commands: list[tuple[list[str], object]] = []

    def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        commands.append((command, options["cwd"]))
        info = Path(command[command.index("--target") + 1]) / f"openai-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Name: openai\nVersion: {version}\n")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(utils.subprocess, "run", run)
    return commands


def build_sandbox_venv(tmp_path: Path, requirements: Path | None) -> Path:
    return utils.create_sandbox_venv(
        tmp_path / "venv",
        requirements,
        "3.11",
        "aarch64-unknown-linux-gnu",
        ("openai", "0.28.1"),
        Path("/host/python"),
        tmp_path,
        tmp_path / "log",
    )


def test_sandbox_venv_holds_linux_wheels_and_the_container_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = fake_linux_install(monkeypatch, "0.28.1")
    venv = build_sandbox_venv(tmp_path, tmp_path / "base.txt")
    command = commands[0][0]
    assert command[command.index("--python-platform") + 1] == "aarch64-unknown-linux-gnu"
    assert command[command.index("--only-binary") + 1] == ":all:"
    assert (venv / "bin/python").readlink() == Path("/usr/local/bin/python3.11")
    assert (venv / "bin/pytest").read_text().startswith("#!/venv/bin/python\n")
    assert (venv / "bin/pytest").stat().st_mode & 0o111


def test_sandbox_venv_must_match_the_verified_sdk_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_linux_install(monkeypatch, "0.27.0")
    with pytest.raises(utils.EnvPrepError, match="0.28.1"):
        build_sandbox_venv(tmp_path, tmp_path / "base.txt")
    with pytest.raises(utils.EnvPrepError, match="No requirements"):
        build_sandbox_venv(tmp_path, None)
