"""Phase A environment preparation: base-venv and target-venv built with uv.

This is the only verification step that may reach a package index. Wheels only, so that no
package build scripts run outside the sandbox.
"""

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from patchwright.schemas.models import ChangeSpec

INDEX_OPTIONS = ("--index-url", "--extra-index-url", "-i ")
TIMEOUT_SECONDS = 900


class EnvPrepError(Exception):
    """An environment could not be built reproducibly; verification must not continue."""


@dataclass(frozen=True)
class Environments:
    base_python: Path
    target_python: Path
    base_sdk_resolved: str
    target_sdk_resolved: str
    warnings: list[str] = field(default_factory=list)


def run_command(command: list[str], cwd: Path, log_path: Path) -> str:
    """Run a command, append its output to the log and return stdout."""
    try:
        result = subprocess.run(
            command, check=False, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise EnvPrepError(f"Could not run {command[0]}: {error}") from error
    with log_path.open("a") as log:
        log.write(f"$ {' '.join(command)}\n{result.stdout}{result.stderr}\n")
    if result.returncode != 0:
        raise EnvPrepError(
            f"`{' '.join(command[:3])}` failed (see {log_path}):\n{result.stderr[-2000:]}"
        )
    return result.stdout


def venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def create_venv(venv_dir: Path, repo: Path, log_path: Path, python: Path | None = None) -> Path:
    """Create an empty venv. Running in `repo` makes uv honour its requires-python."""
    command = ["uv", "venv", "--clear", str(venv_dir)]
    if python:
        command += ["--python", str(python)]
    run_command(command, repo, log_path)
    return venv_python(venv_dir)


def install_requirements(python: Path, requirements: Path, repo: Path, log_path: Path) -> None:
    command = [
        "uv",
        "pip",
        "install",
        "--python",
        str(python),
        "--only-binary",
        ":all:",
        "-r",
        str(requirements),
    ]
    run_command(command, repo, log_path)


def get_installed_version(python: Path, package: str, repo: Path, log_path: Path) -> str:
    code = "import sys; from importlib.metadata import version; print(version(sys.argv[1]))"
    return run_command([str(python), "-I", "-c", code, package], repo, log_path).strip()


def freeze(python: Path, repo: Path, log_path: Path) -> list[str]:
    return run_command(
        ["uv", "pip", "freeze", "--python", str(python)], repo, log_path
    ).splitlines()


def base_requirements(repo: Path, run_dir: Path, log_path: Path) -> Path:
    """Return a requirements file describing the repo's locked dependency set."""
    if (repo / "uv.lock").is_file():
        output = run_dir / "base-requirements.txt"
        command = [
            "uv",
            "export",
            "--locked",
            "--all-extras",
            "--all-groups",
            "--no-emit-project",
            "--no-emit-workspace",
            "-o",
            str(output),
        ]
        run_command(command, repo, log_path)
        reject_local_dependencies(output)
        return output
    # Never fall back to requirements.txt when a lockfile we cannot read is the real source of truth.
    for lockfile in ("poetry.lock", "Pipfile.lock"):
        if (repo / lockfile).is_file():
            raise EnvPrepError(
                f"{lockfile} is not supported yet (supported: uv.lock, pinned requirements.txt)"
            )
    requirements = repo / "requirements.txt"
    if not requirements.is_file():
        raise EnvPrepError("No supported dependency file (uv.lock or pinned requirements.txt)")
    check_fully_pinned(requirements)
    return requirements


def reject_local_dependencies(requirements: Path) -> None:
    """Local path dependencies would mean building customer code outside the sandbox."""
    for line in requirements.read_text().splitlines():
        if line.startswith(("-e ", ".", "/", "file:")) or " @ file:" in line:
            raise EnvPrepError(f"Local path dependencies are not supported: {line}")


def requirement_lines(requirements: Path) -> list[str]:
    """Lines of a requirements file without comments, hashes or line continuations."""
    lines = []
    for raw in requirements.read_text().splitlines():
        line = raw.split(" #")[0].split("--hash")[0].strip().rstrip("\\").strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def check_fully_pinned(requirements: Path) -> None:
    for line in requirement_lines(requirements):
        if line.startswith(INDEX_OPTIONS):
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement as error:
            raise EnvPrepError(f"Unsupported requirements.txt line: {line}") from error
        specifiers = list(requirement.specifier)
        pinned = (
            len(specifiers) == 1
            and specifiers[0].operator == "=="
            and "*" not in specifiers[0].version
        )
        if requirement.url or not pinned:
            raise EnvPrepError(
                f"requirements.txt is not reproducible, `{line}` is not pinned with =="
            )


def unlisted_packages(requirements: Path, installed: list[str]) -> list[str]:
    lines = [line for line in requirement_lines(requirements) if not line.startswith("-")]
    listed = {canonicalize_name(Requirement(line).name) for line in lines}
    return [line for line in installed if canonicalize_name(line.split("==")[0]) not in listed]


def write_target_requirements(
    repo: Path,
    run_dir: Path,
    base_packages: list[str],
    source: Path,
    spec: ChangeSpec,
    base_python: Path,
    log_path: Path,
) -> Path:
    """Resolve the base set with only the SDK upgraded.

    uv keeps the pins already present in the output file unless they conflict, so unrelated
    transitive dependencies only move when the new SDK requires it.
    """
    sdk = canonicalize_name(spec.sdk_package)
    others = [
        line
        for line in base_packages
        if canonicalize_name(line.split("==")[0].split(" @ ")[0]) != sdk
    ]
    wanted = [line if " @ " in line else line.split("==")[0] for line in others]
    options = [line for line in requirement_lines(source) if line.startswith(INDEX_OPTIONS)]
    input_file, output_file = (
        run_dir / "target-requirements.in",
        run_dir / "target-requirements.txt",
    )
    input_file.write_text(
        "\n".join([*options, *wanted, f"{spec.sdk_package}{spec.target_sdk_range}"]) + "\n"
    )
    output_file.write_text("\n".join(others) + "\n")
    command = [
        "uv",
        "pip",
        "compile",
        str(input_file),
        "-o",
        str(output_file),
        "--python",
        str(base_python),
        "--upgrade-package",
        spec.sdk_package,
        "--only-binary",
        ":all:",
        "--emit-index-url",
    ]
    run_command(command, repo, log_path)
    return output_file


def check_version(package: str, version: str, allowed: str, label: str) -> None:
    if not SpecifierSet(allowed).contains(version, prereleases=True):
        raise EnvPrepError(f"{label} {package}=={version} is outside the expected range {allowed}")


def prepare_environments(repo: Path, run_dir: Path, spec: ChangeSpec) -> Environments:
    """Build base-venv from the repo's dependencies, then target-venv with the SDK upgraded."""
    log_path = run_dir / "install.log"
    requirements = base_requirements(repo, run_dir, log_path)

    base_python = create_venv(run_dir / "base-venv", repo, log_path)
    install_requirements(base_python, requirements, repo, log_path)
    base_version = get_installed_version(base_python, spec.sdk_package, repo, log_path)
    check_version(spec.sdk_package, base_version, spec.affected_sdk_range, "Base")
    base_packages = freeze(base_python, repo, log_path)

    warnings = []
    if requirements.parent == repo and (extra := unlisted_packages(requirements, base_packages)):
        warnings.append(
            f"requirements.txt does not lock these transitive dependencies: {', '.join(extra)}"
        )

    target_requirements = write_target_requirements(
        repo, run_dir, base_packages, requirements, spec, base_python, log_path
    )
    target_python = create_venv(run_dir / "target-venv", repo, log_path, python=base_python)
    install_requirements(target_python, target_requirements, repo, log_path)
    target_version = get_installed_version(target_python, spec.sdk_package, repo, log_path)
    check_version(spec.sdk_package, target_version, spec.target_sdk_range, "Target")

    return Environments(base_python, target_python, base_version, target_version, warnings)
