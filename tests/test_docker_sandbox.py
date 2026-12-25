import json
import subprocess
from pathlib import Path

import pytest

from patchwright.verify import docker_sandbox as sandbox

IMAGE = sandbox.SandboxImage("sha256:abc", "3.11", "aarch64-unknown-linux-gnu")


class FakeDocker:
    """Stands in for the docker CLI and records every command."""

    def __init__(self, exit_code: int = 0, output: bytes = b"1 passed\n") -> None:
        self.exit_code, self.output = exit_code, output
        self.error: Exception | None = None
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, command: list[str], **options) -> subprocess.CompletedProcess:
        self.calls.append((command, options))
        if command[1] != "run":
            return subprocess.CompletedProcess(command, 0, "", "")
        options["stdout"].write(self.output)
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(command, self.exit_code)

    @property
    def run_command(self) -> list[str]:
        return next(command for command, _ in self.calls if command[1] == "run")


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(sandbox.subprocess, "run", fake)
    return fake


def run(tmp_path: Path, writable: bool = False) -> sandbox.Execution:
    for name in ("repo", "venv", "run/l2"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return sandbox.run_tests(
        "l2_base", IMAGE, tmp_path / "repo", tmp_path / "venv", tmp_path / "run/l2", writable
    )


def option(command: list[str], name: str) -> list[str]:
    return [command[i + 1] for i, part in enumerate(command) if part == name]


def assert_removed(docker: FakeDocker) -> None:
    name = option(docker.run_command, "--name")[0]
    assert docker.calls[-1][0] == ["docker", "rm", "--force", name]


@pytest.mark.parametrize("writable", [False, True])
def test_every_documented_restriction_is_enforced(
    tmp_path: Path, docker: FakeDocker, writable: bool
) -> None:
    run(tmp_path, writable)
    command = docker.run_command
    expected = {
        "--network": ["none"],
        "--cpus": ["2"],
        "--memory": ["2g"],
        "--memory-swap": ["2g"],
        "--pids-limit": ["256"],
        "--cap-drop": ["ALL"],
        "--security-opt": ["no-new-privileges"],
        "--user": ["10001:10001"],
        "-e": ["PYTHONDONTWRITEBYTECODE=1", "OPENAI_API_KEY=sk-dummy"],
    }
    assert {name: option(command, name) for name in expected} == expected
    assert "--read-only" in command and "--rm" in command
    assert "--privileged" not in command and "docker.sock" not in " ".join(command)
    assert "/tmp:rw,noexec,size=256m" in option(command, "--tmpfs")
    scratch = "/work:rw,noexec,size=256m,mode=1777"
    assert (scratch in option(command, "--tmpfs")) == writable
    source = "/src" if writable else "/work"
    assert option(command, "-v") == [
        f"{tmp_path}/repo:{source}:ro",
        f"{tmp_path}/venv:/venv:ro",
    ]
    assert command[-7:] == (
        ["timeout", "300", "/venv/bin/pytest", "-x", "-q", "-o", "cache_dir=/tmp/pytest_cache"]
    )


def test_command_is_an_argument_list_and_paths_stay_single_arguments(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root = tmp_path / "a; touch $(x) &"
    run(root)
    assert f"{root}/repo:/work:ro" in docker.run_command
    assert all(not options.get("shell") for _, options in docker.calls)


def test_path_with_colon_is_refused(tmp_path: Path, docker: FakeDocker) -> None:
    with pytest.raises(sandbox.SandboxError, match="':'"):
        run(tmp_path / "x:")
    assert docker.calls == []


def test_credentials_in_the_repo_are_hidden(tmp_path: Path, docker: FakeDocker) -> None:
    (tmp_path / "repo/.git").mkdir(parents=True)
    (tmp_path / "repo/.env").write_text("KEY=x")
    run(tmp_path)
    assert "/work/.git:ro,size=1m" in option(docker.run_command, "--tmpfs")
    mounts = option(docker.run_command, "-v")
    assert f"{tmp_path}/run/empty:/work/.env:ro" in mounts
    assert (tmp_path / "run/empty").read_bytes() == b""


def test_pytest_failure_is_a_result_with_its_log(tmp_path: Path, docker: FakeDocker) -> None:
    docker.exit_code, docker.output = 1, b"\x1b[31m1 failed\x1b[0m\n"
    execution = run(tmp_path)
    assert (execution.exit_code, execution.timed_out) == (1, False)
    assert sandbox.read_output(Path(execution.log_path)) == "1 failed\n"
    assert_removed(docker)


def test_timeout_inside_the_container(tmp_path: Path, docker: FakeDocker) -> None:
    docker.exit_code = 124
    assert run(tmp_path).timed_out


def test_timeout_of_the_docker_command(tmp_path: Path, docker: FakeDocker) -> None:
    docker.error = subprocess.TimeoutExpired("docker", 360)
    execution = run(tmp_path)
    assert execution.timed_out
    assert Path(execution.log_path).read_bytes() == b"1 passed\n"
    assert_removed(docker)


@pytest.mark.parametrize("exit_code", [125, 126, 127])
def test_docker_errors_are_not_test_failures(
    tmp_path: Path, docker: FakeDocker, exit_code: int
) -> None:
    docker.exit_code, docker.output = exit_code, b"no such image"
    with pytest.raises(sandbox.SandboxError, match="no such image"):
        run(tmp_path)
    assert_removed(docker)


def test_failed_copy_is_not_a_test_failure(tmp_path: Path, docker: FakeDocker) -> None:
    docker.exit_code = sandbox.COPY_FAILED_EXIT_CODE
    with pytest.raises(sandbox.SandboxError, match="does not fit"):
        run(tmp_path, writable=True)


def test_interruption_still_removes_the_container(tmp_path: Path, docker: FakeDocker) -> None:
    docker.error = KeyboardInterrupt()  # type: ignore[assignment]
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path)
    assert_removed(docker)


def inspect_with(monkeypatch: pytest.MonkeyPatch, exit_code: int, stdout: str) -> None:
    result = subprocess.CompletedProcess([], exit_code, stdout, "No such image")
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *args, **options: result)


def test_image_details_are_read_without_running_it(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {"Env": ["PATH=/usr/bin", "PYTHON_VERSION=3.11.9"]}
    details = [{"Id": "sha256:abc", "Architecture": "arm64", "Config": config}]
    inspect_with(monkeypatch, 0, json.dumps(details))
    assert sandbox.find_image() == IMAGE


def test_missing_or_foreign_image(monkeypatch: pytest.MonkeyPatch) -> None:
    inspect_with(monkeypatch, 1, "")
    with pytest.raises(sandbox.SandboxError, match="docker build"):
        sandbox.find_image()
    details = [{"Id": "x", "Architecture": "arm64", "Config": {"Env": []}}]
    inspect_with(monkeypatch, 0, json.dumps(details))
    with pytest.raises(sandbox.SandboxError, match="not a supported"):
        sandbox.find_image()


def test_docker_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args: object, **options: object) -> None:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(sandbox.subprocess, "run", missing)
    with pytest.raises(sandbox.SandboxError, match="not available"):
        sandbox.find_image()


def test_hides_git_worktree_file_as_empty_mount(tmp_path: Path, docker: FakeDocker) -> None:
    for name in ("repo", "venv", "run/l2"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "repo" / ".git").write_text("gitdir: /host/secret/.git/worktrees/wt\n")
    sandbox.run_tests(
        "l2_wt", IMAGE, tmp_path / "repo", tmp_path / "venv", tmp_path / "run/l2", writable_copy=False
    )
    mounts = option(docker.run_command, "-v")
    assert any(m.endswith(":/work/.git:ro") for m in mounts)
