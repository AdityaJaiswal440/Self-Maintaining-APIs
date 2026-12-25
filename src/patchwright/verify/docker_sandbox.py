"""Runs pytest inside a restricted Docker container (ARCHITECTURE.md 6.5 and 9.3).

This is the only place where customer code is executed. There is no host fallback.
"""

import json
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from patchwright.schemas.models import Strict
from patchwright.verify.l1_static import repo_files

IMAGE = "patchwright-sandbox:1"
DOCKERFILE = Path(__file__).with_name("sandbox.Dockerfile")
UV_PLATFORMS = {"amd64": "x86_64-unknown-linux-gnu", "arm64": "aarch64-unknown-linux-gnu"}

TEST_TIMEOUT_SECONDS = 300
# `timeout` inside the container normally fires first. This also covers a test that ignores it.
HOST_TIMEOUT_SECONDS = TEST_TIMEOUT_SECONDS + 60
TIMEOUT_EXIT_CODE = 124
COPY_FAILED_EXIT_CODE = 97
DOCKER_ERROR_EXIT_CODES = {125, 126, 127}  # docker itself, or the command, could not start
MAX_OUTPUT_BYTES = 1_000_000

SCRATCH = "rw,noexec,size=256m"
RESTRICTIONS = [
    *("--network", "none", "--read-only", "--tmpfs", f"/tmp:{SCRATCH}"),
    *("--cpus", "2", "--memory", "2g", "--memory-swap", "2g", "--pids-limit", "256"),
    *("--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "10001:10001"),
]
PYTEST = ["timeout", str(TEST_TIMEOUT_SECONDS), "/venv/bin/pytest", "-x", "-q"]
PYTEST += ["-o", "cache_dir=/tmp/pytest_cache"]
# A constant script: the pytest command is passed as "$@", so nothing is interpolated into it.
COPY_THEN_RUN = f'cp -R /src/. /work || exit {COPY_FAILED_EXIT_CODE}; exec "$@"'


class SandboxError(Exception):
    """Docker could not run the tests, which is different from the tests failing."""


@dataclass(frozen=True)
class SandboxImage:
    image_id: str  # content hash, so base and patched are guaranteed to use the same image
    python_version: str  # e.g. "3.11"
    uv_platform: str


class Execution(Strict):
    """What happened in one container. Never contains environment variables."""

    name: str
    command: list[str]
    exit_code: int
    timed_out: bool
    seconds: float
    writable_copy: bool
    log_path: str


def run_docker(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a short docker management command."""
    try:
        return subprocess.run(
            ["docker", *arguments], check=False, capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError(f"Docker is not available: {error}") from error


def find_image() -> SandboxImage:
    """Locate the sandbox image and read its Python version and CPU architecture."""
    result = run_docker(["image", "inspect", IMAGE])
    if result.returncode != 0:
        build = f"docker build -t {IMAGE} -f {DOCKERFILE} {DOCKERFILE.parent}"
        raise SandboxError(
            f"Sandbox image {IMAGE} is unavailable: {result.stderr.strip()}\nBuild it with: {build}"
        )
    try:
        details = json.loads(result.stdout)[0]
        environment = dict(item.split("=", 1) for item in details["Config"]["Env"])
        major, minor = environment["PYTHON_VERSION"].split(".")[:2]
        return SandboxImage(
            details["Id"], f"{major}.{minor}", UV_PLATFORMS[details["Architecture"]]
        )
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise SandboxError(f"{IMAGE} is not a supported sandbox image: {error!r}") from error


def read_only_mount(source: Path, target: str) -> list[str]:
    # A colon would be read as a separator and could change what gets mounted where.
    if ":" in str(source) or ":" in target:
        raise SandboxError(f"Paths containing ':' cannot be mounted safely: {source}")
    return ["-v", f"{source}:{target}:ro"]


def hide_credentials(repo: Path, mount_point: str, empty_file: Path) -> list[str]:
    """Cover .git (dir or worktree file) and .env files inside the mounted repo."""
    options = []
    dot_git = repo / ".git"
    if dot_git.is_dir():
        options += ["--tmpfs", f"{mount_point}/.git:ro,size=1m"]
    elif dot_git.is_file():
        options += read_only_mount(empty_file, f"{mount_point}/.git")
    for file in repo_files(repo):
        if Path(file).name == ".env" or Path(file).name.startswith(".env."):
            options += read_only_mount(empty_file, f"{mount_point}/{file}")
    return options


def build_command(
    container: str,
    image: SandboxImage,
    repo: Path,
    venv: Path,
    empty_file: Path,
    writable_copy: bool,
    *,
    extra_mounts: list[tuple[Path, str, str]] | None = None,
    extra_env: dict[str, str] | None = None,
    extra_pytest_args: list[str] | None = None,
) -> list[str]:
    """Build the docker command. The host worktree is always mounted read-only."""
    source = "/src" if writable_copy else "/work"
    command = ["docker", "run", "--rm", "--pull", "never", "--name", container, *RESTRICTIONS]
    command += ["-e", "PYTHONDONTWRITEBYTECODE=1", "--workdir", "/work"]
    # Without a key, code that creates `OpenAI()` at import cannot even be loaded.
    command += ["-e", "OPENAI_API_KEY=sk-dummy"]
    for key, value in sorted((extra_env or {}).items()):
        command += ["-e", f"{key}={value}"]
    command += read_only_mount(repo, source) + hide_credentials(repo, source, empty_file)
    command += read_only_mount(venv, "/venv")
    for host_path, container_path, mode in extra_mounts or []:
        if ":" in str(host_path) or ":" in container_path:
            raise SandboxError(f"Paths containing ':' cannot be mounted safely: {host_path}")
        command += ["-v", f"{host_path}:{container_path}:{mode}"]
    pytest_cmd = [*PYTEST, *(extra_pytest_args or [])]
    if writable_copy:
        # Without mode=1777 this tmpfs belongs to root and the sandbox user cannot fill it.
        command += ["--tmpfs", f"/work:{SCRATCH},mode=1777", image.image_id]
        return [*command, "sh", "-c", COPY_THEN_RUN, "sh", *pytest_cmd]
    return [*command, image.image_id, *pytest_cmd]


def run_tests(
    name: str,
    image: SandboxImage,
    repo: Path,
    venv: Path,
    log_dir: Path,
    writable_copy: bool,
    *,
    extra_mounts: list[tuple[Path, str, str]] | None = None,
    extra_env: dict[str, str] | None = None,
    extra_pytest_args: list[str] | None = None,
) -> Execution:
    """Run the repo's tests in a fresh container, writing all output to `<name>.log`."""
    container = f"patchwright-l2-{uuid.uuid4().hex}"
    log_path, empty_file = log_dir / f"{name}.log", log_dir.parent / "empty"
    empty_file.touch()
    command = build_command(
        container,
        image,
        repo,
        venv,
        empty_file,
        writable_copy,
        extra_mounts=extra_mounts,
        extra_env=extra_env,
        extra_pytest_args=extra_pytest_args,
    )
    started = time.monotonic()
    try:
        with log_path.open("wb") as log:
            exit_code = subprocess.run(
                command,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=HOST_TIMEOUT_SECONDS,
            ).returncode
    except subprocess.TimeoutExpired:
        exit_code = TIMEOUT_EXIT_CODE
    except OSError as error:
        raise SandboxError(f"Docker is not available: {error}") from error
    finally:
        # --rm removes the container when it exits; this covers timeouts and interruptions.
        run_docker(["rm", "--force", container])
    if exit_code in DOCKER_ERROR_EXIT_CODES:
        raise SandboxError(f"Container could not start ({exit_code}): {read_output(log_path)}")
    if writable_copy and exit_code == COPY_FAILED_EXIT_CODE:
        raise SandboxError(f"Repo does not fit the writable scratch copy (see {log_path})")
    return Execution(
        name=name,
        command=command,
        exit_code=exit_code,
        timed_out=exit_code == TIMEOUT_EXIT_CODE,
        seconds=round(time.monotonic() - started, 1),
        writable_copy=writable_copy,
        log_path=str(log_path),
    )


def read_output(log_path: Path) -> str:
    """End of the log without colour codes. pytest prints failures and the summary last."""
    with log_path.open("rb") as log:
        size = log.seek(0, 2)
        log.seek(max(0, size - MAX_OUTPUT_BYTES))
        text = log.read().decode(errors="replace")
    return re.sub(r"\x1b\[[0-9;]*m", "", text)
