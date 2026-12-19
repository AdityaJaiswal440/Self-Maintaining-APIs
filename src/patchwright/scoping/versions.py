"""Read-only lockfile and manifest parsers for Python SDK version scoping."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name

from patchwright.schemas import DetectedSdk

IGNORED_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".patchwright",
    "node_modules",
    "build",
    "dist",
    "__pycache__",
})

_EXACT_PIN_RE = re.compile(r"^==\s*([A-Za-z0-9_.+-]+)$")
_POETRY_CARET_RE = re.compile(r"^\^(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_POETRY_TILDE_RE = re.compile(r"^~(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def iter_repo_files(repo_root: Path, *, suffix: str | None = None) -> list[Path]:
    """Walk repo_root yielding files while skipping virtualenvs, git, and build dirs."""
    matches: list[Path] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        for fname in sorted(files):
            if suffix is not None and not fname.endswith(suffix):
                continue
            matches.append(Path(root) / fname)
    return matches


def _poetry_constraint_to_pep440(spec: str) -> str:
    """Convert common Poetry ^ and ~ constraints into PEP 440 specifier strings."""
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    out: list[str] = []
    for part in parts:
        if m := _POETRY_CARET_RE.match(part):
            major = int(m.group(1))
            minor = int(m.group(2) or 0)
            patch = int(m.group(3) or 0)
            base = f"{major}.{minor}.{patch}"
            if major > 0:
                upper = f"{major + 1}.0.0"
            elif minor > 0:
                upper = f"0.{minor + 1}.0"
            else:
                upper = f"0.0.{patch + 1}"
            out.append(f">={base},<{upper}")
        elif m := _POETRY_TILDE_RE.match(part):
            major = int(m.group(1))
            minor_s = m.group(2)
            patch_s = m.group(3)
            if minor_s is None:
                out.append(f">={major}.0.0,<{major + 1}.0.0")
            else:
                minor = int(minor_s)
                patch = int(patch_s or 0)
                out.append(f">={major}.{minor}.{patch},<{major}.{minor + 1}.0")
        elif part == "*":
            continue
        elif part[0].isdigit():
            out.append(f"=={part}")
        else:
            out.append(part)
    return ",".join(out)


def _extract_exact_pin(spec_str: str | None) -> str | None:
    if not spec_str:
        return None
    m = _EXACT_PIN_RE.match(spec_str.strip())
    if m and "*" not in m.group(1):
        return m.group(1)
    return None


def _parse_uv_or_poetry_lock(lock_path: Path) -> dict[str, DetectedSdk]:
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = data.get("package", [])
    found: dict[str, DetectedSdk] = {}
    if not isinstance(packages, list):
        return found
    rel = lock_path.name
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        raw_name = pkg.get("name")
        version = pkg.get("version")
        if isinstance(raw_name, str) and isinstance(version, str):
            norm = canonicalize_name(raw_name)
            found[norm] = DetectedSdk(
                package=norm,
                declared_spec=None,
                resolved_version=version,
                source_file=rel,
                source_kind="lockfile",
            )
    return found


def _parse_pipfile_lock(lock_path: Path) -> dict[str, DetectedSdk]:
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    found: dict[str, DetectedSdk] = {}
    for section in ("default", "develop"):
        entries = data.get(section, {})
        if not isinstance(entries, dict):
            continue
        for raw_name, meta in entries.items():
            if not isinstance(meta, dict):
                continue
            ver = meta.get("version")
            if isinstance(ver, str):
                norm = canonicalize_name(raw_name)
                pinned = _extract_exact_pin(ver) or ver.lstrip("=")
                found[norm] = DetectedSdk(
                    package=norm,
                    declared_spec=ver,
                    resolved_version=pinned,
                    source_file=lock_path.name,
                    source_kind="lockfile",
                )
    return found


def _record_requirement(
    req_str: str,
    *,
    source_file: str,
    into: dict[str, tuple[str | None, str]],
) -> None:
    try:
        req = Requirement(req_str)
    except InvalidRequirement:
        return
    norm = canonicalize_name(req.name)
    spec_text = str(req.specifier) if req.specifier else None
    if norm not in into:
        into[norm] = (spec_text, source_file)


def _parse_pyproject(pyproject_path: Path, rel_name: str) -> tuple[dict[str, tuple[str | None, str]], list[str]]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    manifests: dict[str, tuple[str | None, str]] = {}
    python_targets: list[str] = []

    project = data.get("project", {})
    if isinstance(project, dict):
        req_py = project.get("requires-python")
        if isinstance(req_py, str):
            python_targets.append(req_py)
        for dep in project.get("dependencies", []) or []:
            if isinstance(dep, str):
                _record_requirement(dep, source_file=rel_name, into=manifests)
        opt_deps = project.get("optional-dependencies", {}) or {}
        if isinstance(opt_deps, dict):
            for group_deps in opt_deps.values():
                if isinstance(group_deps, list):
                    for dep in group_deps:
                        if isinstance(dep, str):
                            _record_requirement(dep, source_file=rel_name, into=manifests)

    dep_groups = data.get("dependency-groups", {}) or {}
    if isinstance(dep_groups, dict):
        for group_deps in dep_groups.values():
            if isinstance(group_deps, list):
                for dep in group_deps:
                    if isinstance(dep, str):
                        _record_requirement(dep, source_file=rel_name, into=manifests)

    poetry = (data.get("tool") or {}).get("poetry") or {}
    if isinstance(poetry, dict):
        for section in ("dependencies", "dev-dependencies"):
            deps = poetry.get(section, {})
            if not isinstance(deps, dict):
                continue
            for raw_name, raw_val in deps.items():
                if raw_name.lower() == "python":
                    if isinstance(raw_val, str):
                        python_targets.append(_poetry_constraint_to_pep440(raw_val) or raw_val)
                    continue
                constraint: str | None = None
                if isinstance(raw_val, str):
                    constraint = _poetry_constraint_to_pep440(raw_val) or None
                elif isinstance(raw_val, dict) and isinstance(raw_val.get("version"), str):
                    constraint = _poetry_constraint_to_pep440(raw_val["version"]) or None
                norm = canonicalize_name(raw_name)
                if norm not in manifests:
                    manifests[norm] = (constraint, rel_name)

    return manifests, python_targets


def _logical_req_lines(raw_text: str) -> list[str]:
    """Join line continuations and strip comments cleanly."""
    lines: list[str] = []
    buf = ""
    for raw_line in raw_text.splitlines():
        stripped = raw_line.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1].strip() + " "
            continue
        combined = (buf + stripped).strip()
        buf = ""
        # Strip inline comments preceded by whitespace or at start
        if "#" in combined:
            idx = combined.find("#")
            if idx == 0 or combined[idx - 1].isspace():
                combined = combined[:idx].strip()
        if combined:
            lines.append(combined)
    if buf.strip():
        lines.append(buf.strip())
    return lines


def _parse_requirements_txt(
    req_path: Path,
    repo_root: Path,
    *,
    visited: set[Path],
    into: dict[str, tuple[str | None, str]],
) -> None:
    resolved = req_path.resolve()
    if resolved in visited or not resolved.is_file():
        return
    visited.add(resolved)

    try:
        rel_name = str(resolved.relative_to(repo_root.resolve()))
    except ValueError:
        rel_name = resolved.name

    for line in _logical_req_lines(resolved.read_text(encoding="utf-8")):
        if line.startswith(("-r ", "--requirement ", "-c ", "--constraint ")):
            parts = line.split(maxsplit=1)
            if len(parts) == 2:
                nested = (resolved.parent / parts[1].strip()).resolve()
                _parse_requirements_txt(nested, repo_root, visited=visited, into=into)
            continue
        if line.startswith(("-", "--")):
            continue
        # Strip trailing --hash=... / --install-option=... tokens
        clean = re.sub(r"\s+--[A-Za-z0-9_-]+(?:=\S+|\s+\S+)?", "", line).strip()
        if not clean or "://" in clean:
            continue
        _record_requirement(clean, source_file=rel_name, into=into)


def collect_sdk_dependencies(
    repo_root: Path,
) -> tuple[list[DetectedSdk], list[str], bool]:
    """
    Parse lockfiles and manifests under repo_root with lockfile precedence.

    Returns (sdks, python_targets, has_pytest).
    """
    root = repo_root.resolve()
    lock_resolved: dict[str, DetectedSdk] = {}
    manifests: dict[str, tuple[str | None, str]] = {}
    python_targets: list[str] = []
    has_pytest = (root / "pytest.ini").is_file() or (root / "tests").is_dir()

    # 1. Lockfiles (strict precedence: uv.lock > poetry.lock > Pipfile.lock)
    for lock_name, parser in (
        ("Pipfile.lock", _parse_pipfile_lock),
        ("poetry.lock", _parse_uv_or_poetry_lock),
        ("uv.lock", _parse_uv_or_poetry_lock),
    ):
        lock_file = root / lock_name
        if lock_file.is_file():
            try:
                lock_resolved.update(parser(lock_file))
            except (OSError, tomllib.TOMLDecodeError, json.JSONDecodeError):
                pass

    # 2. Manifests: pyproject.toml and requirements*.txt
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            py_manifests, py_targets = _parse_pyproject(pyproject, "pyproject.toml")
            manifests.update(py_manifests)
            python_targets.extend(py_targets)
            raw_py = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            if "pytest" in (raw_py.get("tool") or {}):
                has_pytest = True
        except (OSError, tomllib.TOMLDecodeError):
            pass

    visited_reqs: set[Path] = set()
    for req_file in sorted(root.glob("requirements*.txt")):
        try:
            _parse_requirements_txt(req_file, root, visited=visited_reqs, into=manifests)
        except OSError:
            pass

    all_packages = sorted(set(lock_resolved.keys()) | set(manifests.keys()))
    if "pytest" in all_packages:
        has_pytest = True

    sdks: list[DetectedSdk] = []
    for pkg in all_packages:
        lock_entry = lock_resolved.get(pkg)
        man_entry = manifests.get(pkg)
        declared_spec = man_entry[0] if man_entry else None
        if lock_entry is not None:
            sdks.append(
                DetectedSdk(
                    package=pkg,
                    declared_spec=declared_spec or lock_entry.declared_spec,
                    resolved_version=lock_entry.resolved_version,
                    source_file=lock_entry.source_file,
                    source_kind="lockfile",
                )
            )
        elif man_entry is not None:
            exact = _extract_exact_pin(man_entry[0])
            sdks.append(
                DetectedSdk(
                    package=pkg,
                    declared_spec=man_entry[0],
                    resolved_version=exact,
                    source_file=man_entry[1],
                    source_kind="manifest",
                )
            )

    return sdks, python_targets, has_pytest


def specifiers_straddle(declared_spec: str, affected_range: str) -> tuple[bool, bool]:
    """
    Determine whether a declared PEP 440 range can match affected versions and/or safe versions.

    Returns (can_match_affected, can_match_unaffected).
    """
    try:
        dec = SpecifierSet(declared_spec)
        aff = SpecifierSet(affected_range)
    except InvalidSpecifier:
        return True, True

    # Probe representative semver points plus explicit specifier boundary versions
    probes: set[str] = {
        "0.1.0",
        "0.27.0",
        "0.28.1",
        "1.0.0",
        "1.30.0",
        "1.45.0",
        "1.60.0",
        "2.0.0",
        "5.0.0",
        "10.0.0",
        "12.0.0",
    }
    for s in list(dec) + list(aff):
        ver = s.version.rstrip(".*")
        if ver:
            probes.add(ver)
            parts = ver.split(".")
            if len(parts) >= 1 and parts[0].isdigit():
                maj = int(parts[0])
                probes.add(f"{maj}.0.1")
                if maj > 0:
                    probes.add(f"{maj - 1}.99.0")
                probes.add(f"{maj + 1}.0.0")

    can_aff = False
    can_unaff = False
    for p in probes:
        try:
            in_dec = dec.contains(p, prereleases=True)
        except InvalidSpecifier:
            continue
        if not in_dec:
            continue
        if aff.contains(p, prereleases=True):
            can_aff = True
        else:
            can_unaff = True
        if can_aff and can_unaff:
            break

    return can_aff, can_unaff
