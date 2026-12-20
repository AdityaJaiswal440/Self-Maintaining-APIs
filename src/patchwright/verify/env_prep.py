"""Phase A environment preparation: base-venv and target-venv built with uv.

This is the only verification step that may reach a package index. Wheels only, so that no
package build scripts run outside the sandbox.
"""

import json
import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from importlib.metadata import distributions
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
    # The files both venvs were installed from, so L2 can rebuild them for Linux.
    base_requirements: Path | None = None
    target_requirements: Path | None = None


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


def _export_poetry_lock(lock_path: Path, output: Path) -> Path:
    """Read-only export of pinned packages from poetry.lock."""
    try:
        data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise EnvPrepError(f"Invalid poetry.lock: {error}") from error
    packages = data.get("package")
    if not isinstance(packages, list) or not packages:
        raise EnvPrepError("poetry.lock contains no resolved packages")
    lines: list[str] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        source = pkg.get("source")
        if isinstance(source, dict) and source.get("type") in {"directory", "file"}:
            raise EnvPrepError(
                f"Local path dependencies are not supported in poetry.lock: {pkg.get('name')}"
            )
        name, version = pkg.get("name"), pkg.get("version")
        if isinstance(name, str) and isinstance(version, str):
            lines.append(f"{name}=={version}")
    if not lines:
        raise EnvPrepError("poetry.lock yielded zero valid pinned packages")
    output.write_text("\n".join(sorted(lines)) + "\n", encoding="utf-8")
    return output


def _export_pipfile_lock(lock_path: Path, output: Path) -> Path:
    """Read-only export of pinned packages from Pipfile.lock."""
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise EnvPrepError(f"Invalid Pipfile.lock: {error}") from error
    if not isinstance(data, dict):
        raise EnvPrepError("Pipfile.lock must be a JSON object")
    lines: list[str] = []
    for section in ("default", "develop"):
        entries = data.get(section)
        if not isinstance(entries, dict):
            continue
        for name, meta in entries.items():
            if not isinstance(meta, dict):
                continue
            if meta.get("path") or meta.get("editable"):
                raise EnvPrepError(
                    f"Local path dependencies are not supported in Pipfile.lock: {name}"
                )
            version = meta.get("version")
            if isinstance(version, str) and version.startswith("=="):
                lines.append(f"{name}{version}")
            elif version is not None:
                raise EnvPrepError(f"Pipfile.lock entry `{name}` is not pinned with ==: {version}")
    if not lines:
        raise EnvPrepError("Pipfile.lock yielded zero valid pinned packages")
    output.write_text("\n".join(sorted(set(lines))) + "\n", encoding="utf-8")
    return output


def _flatten_requirements(req_path: Path, *, visited: set[Path], lines_out: list[str]) -> None:
    resolved = req_path.resolve()
    if resolved in visited:
        raise EnvPrepError(f"Cyclic -r/-c requirement include: {req_path}")
    if not resolved.is_file():
        raise EnvPrepError(f"Included requirement file not found: {req_path}")
    visited.add(resolved)
    for line in requirement_lines(resolved):
        if line.startswith(("-r ", "--requirement ", "-c ", "--constraint ")):
            parts = line.split(maxsplit=1)
            if len(parts) != 2:
                raise EnvPrepError(f"Malformed requirement include line: {line}")
            _flatten_requirements(
                (resolved.parent / parts[1].strip()), visited=visited, lines_out=lines_out
            )
        else:
            lines_out.append(line)


def base_requirements(repo: Path, run_dir: Path, log_path: Path) -> Path:
    """Return a reproducible requirements file describing the repo's locked dependency set."""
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
    if (repo / "poetry.lock").is_file():
        return _export_poetry_lock(repo / "poetry.lock", run_dir / "base-requirements.txt")
    if (repo / "Pipfile.lock").is_file():
        return _export_pipfile_lock(repo / "Pipfile.lock", run_dir / "base-requirements.txt")
    for unsupported in ("pdm.lock", "conda-lock.yml"):
        if (repo / unsupported).is_file():
            raise EnvPrepError(
                f"{unsupported} is not supported yet (supported: uv.lock, poetry.lock, Pipfile.lock, pinned requirements.txt)"
            )
    requirements = repo / "requirements.txt"
    if not requirements.is_file():
        raise EnvPrepError(
            "No supported dependency file (uv.lock, poetry.lock, Pipfile.lock, or pinned requirements.txt)"
        )
    flattened: list[str] = []
    _flatten_requirements(requirements, visited=set(), lines_out=flattened)
    flattened_path = run_dir / "base-requirements.txt"
    flattened_path.write_text("\n".join(flattened) + "\n", encoding="utf-8")
    reject_local_dependencies(flattened_path)
    check_fully_pinned(flattened_path)
    return (
        flattened_path
        if any(
            line.startswith(("-r ", "--requirement ", "-c ", "--constraint "))
            for line in requirement_lines(requirements)
        )
        else requirements
    )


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

    return Environments(
        base_python,
        target_python,
        base_version,
        target_version,
        warnings,
        requirements,
        target_requirements,
    )


def create_sandbox_venv(
    venv_dir: Path,
    requirements: Path | None,
    python_version: str,
    uv_platform: str,
    sdk: tuple[str, str],
    host_python: Path,
    repo: Path,
    log_path: Path,
) -> Path:
    """Build a venv for the Linux sandbox, where it is mounted at /venv.

    The host venvs cannot be mounted instead: their interpreter links and compiled packages
    belong to the host, which may be macOS. uv only unpacks Linux wheels here, it runs nothing.
    """
    if requirements is None:
        raise EnvPrepError("No requirements file to build the sandbox environment from")
    shutil.rmtree(venv_dir, ignore_errors=True)
    packages = venv_dir / "lib" / f"python{python_version}" / "site-packages"
    packages.mkdir(parents=True)
    command = ["uv", "pip", "install", "--python", str(host_python), "--target", str(packages)]
    command += ["--python-version", python_version, "--python-platform", uv_platform]
    command += ["--only-binary", ":all:", "-r", str(requirements)]
    run_command(command, repo, log_path)

    name, version = sdk
    installed = {canonicalize_name(d.name): d.version for d in distributions(path=[str(packages)])}
    if installed.get(canonicalize_name(name)) != version:
        raise EnvPrepError(f"The sandbox environment does not contain {name}=={version}")

    # Same layout as a real venv, but pointing at the interpreter inside the sandbox image.
    interpreter = f"/usr/local/bin/python{python_version}"
    (venv_dir / "pyvenv.cfg").write_text("home = /usr/local/bin\n")
    (venv_dir / "bin").mkdir()
    (venv_dir / "bin" / "python").symlink_to(interpreter)
    pytest_script = venv_dir / "bin" / "pytest"
    pytest_script.write_text(
        "#!/venv/bin/python\nimport sys\nfrom pytest import console_main\nsys.exit(console_main())\n"
    )
    pytest_script.chmod(0o755)
    return venv_dir
