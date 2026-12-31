"""Update and verify SDK dependency pins in requirements*.txt and pyproject.toml (Phase 4B.1)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from patchwright.discovery.python_adapter import iter_repo_files
from patchwright.patch.diff_utils import split_lines_keepends, unified_diff_git
from patchwright.schemas.models import ChangeSpec, FilePatch, PatchPlan, PatchRole

_PIP_OPTION_PREFIXES = (
    "-r ",
    "--requirement",
    "-c ",
    "--constraint",
    "-e ",
    "--editable",
    "-i ",
    "--index-url",
    "--extra-index-url",
    "--find-links",
    "-f ",
    "--trusted-host",
    "--no-binary",
    "--only-binary",
    "--pre",
)

_TOML_STRING_RE = re.compile(r"""(?P<quote>["'])(?P<val>[^"']+)(?P=quote)""")


def _split_req_line(raw_line: str) -> tuple[str, str, str, str]:
    """Split a requirements line into (indent, core_req, suffix, line_ending)."""
    ending = ""
    if raw_line.endswith("\r\n"):
        ending = "\r\n"
        body = raw_line[:-2]
    elif raw_line.endswith("\n"):
        ending = "\n"
        body = raw_line[:-1]
    else:
        body = raw_line

    stripped = body.lstrip()
    indent = body[: len(body) - len(stripped)]

    comment_idx = -1
    in_quote: str | None = None
    for idx, ch in enumerate(stripped):
        if ch in {"'", '"'}:
            in_quote = None if in_quote == ch else (ch if in_quote is None else in_quote)
        elif ch == "#" and in_quote is None and (idx == 0 or stripped[idx - 1].isspace()):
            comment_idx = idx
            break

    if comment_idx >= 0:
        core = stripped[:comment_idx].rstrip()
        comment = stripped[comment_idx:]
        ws_before_comment = stripped[len(core) : comment_idx]
        suffix = f"{ws_before_comment}{comment}"
    else:
        core = stripped.rstrip()
        suffix = stripped[len(core) :]
    return indent, core, suffix, ending


def _needs_bump(req: Requirement, target_range: SpecifierSet, target_resolved: str | None) -> bool:
    """Return True if `req.specifier` pins or caps below `target_range`."""
    if not req.specifier:
        return False

    # Check if exact pin (== or ===) violates target_range
    for spec in req.specifier:
        if spec.operator in {"==", "==="}:
            raw_v = spec.version.rstrip(".*")
            try:
                ver = Version(raw_v)
            except InvalidVersion:
                return True
            return not target_range.contains(ver, prereleases=True)

    # Check resolved target if known
    if target_resolved:
        try:
            ver = Version(target_resolved)
            if not req.specifier.contains(ver, prereleases=True):
                return True
        except InvalidVersion:
            pass

    # Check against target_range lower bounds (e.g., `openai<1`, `stripe>=10.0,<12.0`)
    probe_versions: list[Version] = []
    for sp in target_range:
        try:
            probe_versions.append(Version(sp.version))
        except InvalidVersion:
            continue
    for pv in probe_versions:
        if target_range.contains(pv, prereleases=True) and not req.specifier.contains(
            pv, prereleases=True
        ):
            return True
    # Also detect loose old lower bound like `openai>=0.28.0` when `>=1.0.0` is needed
    for sp in req.specifier:
        if sp.operator in {">=", ">", "~="}:
            try:
                sv = Version(sp.version.rstrip(".*"))
            except InvalidVersion:
                continue
            if not target_range.contains(sv, prereleases=True):
                return True
    return False


def _format_updated_req(
    req: Requirement,
    target_range_str: str,
    target_resolved: str | None,
) -> str:
    extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
    marker = f"; {req.marker}" if req.marker else ""
    has_exact_pin = any(sp.operator == "==" for sp in req.specifier)
    if has_exact_pin and target_resolved:
        try:
            ver = Version(target_resolved)
            if SpecifierSet(target_range_str).contains(ver, prereleases=True):
                return f"{req.name}{extras}=={target_resolved}{marker}"
        except InvalidVersion:
            pass
    return f"{req.name}{extras}{target_range_str}{marker}"


def _find_manifest_paths(repo_root: Path) -> list[str]:
    paths: list[str] = []
    for p in iter_repo_files(repo_root):
        rel = p.relative_to(repo_root).as_posix()
        name = p.name.lower()
        if (name.startswith("requirements") and name.endswith(".txt")) or name == "pyproject.toml":
            paths.append(rel)
    return sorted(paths)


def _rewrite_requirements_txt(
    content: str,
    *,
    sdk_canonical: str,
    target_range: SpecifierSet,
    target_range_str: str,
    target_resolved: str | None,
) -> tuple[str, bool]:
    lines = split_lines_keepends(content)
    out: list[str] = []
    changed = False
    for raw in lines:
        indent, core, suffix, ending = _split_req_line(raw)
        if not core or core.startswith("#") or core.lower().startswith(_PIP_OPTION_PREFIXES):
            out.append(raw)
            continue
        try:
            req = Requirement(core)
        except InvalidRequirement:
            out.append(raw)
            continue
        if canonicalize_name(req.name) == sdk_canonical and _needs_bump(
            req, target_range, target_resolved
        ):
            updated = _format_updated_req(req, target_range_str, target_resolved)
            out.append(f"{indent}{updated}{suffix}{ending}")
            changed = True
        else:
            out.append(raw)
    return "".join(out), changed


def _rewrite_pyproject_toml(
    content: str,
    *,
    sdk_canonical: str,
    target_range: SpecifierSet,
    target_range_str: str,
    target_resolved: str | None,
) -> tuple[str, bool]:
    try:
        parsed = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        return content, False

    # Collect exact normalized dependency strings that need updating from PEP 621 / dependency-groups
    to_replace: dict[str, str] = {}
    project = parsed.get("project", {})
    dep_lists: list[list[str]] = []
    if isinstance(project.get("dependencies"), list):
        dep_lists.append([d for d in project["dependencies"] if isinstance(d, str)])
    for opt_list in (project.get("optional-dependencies") or {}).values():
        if isinstance(opt_list, list):
            dep_lists.append([d for d in opt_list if isinstance(d, str)])
    for grp_list in (parsed.get("dependency-groups") or {}).values():
        if isinstance(grp_list, list):
            dep_lists.append([d for d in grp_list if isinstance(d, str)])

    for deps in dep_lists:
        for dep_str in deps:
            try:
                req = Requirement(dep_str)
            except InvalidRequirement:
                continue
            if canonicalize_name(req.name) == sdk_canonical and _needs_bump(
                req, target_range, target_resolved
            ):
                to_replace[dep_str] = _format_updated_req(req, target_range_str, target_resolved)

    if not to_replace:
        return content, False

    lines = split_lines_keepends(content)
    out: list[str] = []
    changed = False
    for raw in lines:
        def _sub(match: re.Match[str]) -> str:
            nonlocal changed
            val = match.group("val")
            if val in to_replace:
                changed = True
                q = match.group("quote")
                return f"{q}{to_replace[val]}{q}"
            return match.group(0)

        out.append(_TOML_STRING_RE.sub(_sub, raw))
    return "".join(out), changed


def update_dependency_manifests(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    plan: PatchPlan,
    target_sdk_resolved: str | None = None,
) -> PatchPlan:
    """Update outdated SDK pins/bounds in requirements*.txt and pyproject.toml within `plan`."""
    root = repo_root.resolve()
    sdk_canonical = canonicalize_name(spec.sdk_package)
    target_range = SpecifierSet(spec.target_sdk_range)

    existing_patched = {p.file for p in plan.patches}
    new_patches = list(plan.patches)

    for rel in _find_manifest_paths(root):
        if rel in existing_patched:
            continue
        fpath = root / rel
        before = fpath.read_text(encoding="utf-8", errors="replace")
        if fpath.name.lower() == "pyproject.toml":
            after, changed = _rewrite_pyproject_toml(
                before,
                sdk_canonical=sdk_canonical,
                target_range=target_range,
                target_range_str=spec.target_sdk_range,
                target_resolved=target_sdk_resolved,
            )
        else:
            after, changed = _rewrite_requirements_txt(
                before,
                sdk_canonical=sdk_canonical,
                target_range=target_range,
                target_range_str=spec.target_sdk_range,
                target_resolved=target_sdk_resolved,
            )
        if not changed:
            continue
        hunk = unified_diff_git(rel, before, after)
        if not hunk:
            continue
        new_patches.append(
            FilePatch(
                file=rel,
                kind="unified_diff_hunk",
                rule_id="bump-sdk-pin",
                hunks=[hunk],
                role=PatchRole.CALL_SITE,
                tier="A_deterministic",
            )
        )

    return plan.model_copy(update={"patches": new_patches})


def verify_dependency_manifests(
    *,
    patched_repo: Path,
    spec: ChangeSpec,
    target_sdk_resolved: str | None,
) -> tuple[bool, list[str]]:
    """Verify every manifest pin for `spec.sdk_package` satisfies `target_sdk_resolved`."""
    root = patched_repo.resolve()
    sdk_canonical = canonicalize_name(spec.sdk_package)
    target_range = SpecifierSet(spec.target_sdk_range)
    errors: list[str] = []

    for rel in _find_manifest_paths(root):
        fpath = root / rel
        text = fpath.read_text(encoding="utf-8", errors="replace")
        reqs: list[Requirement] = []
        if fpath.name.lower() == "pyproject.toml":
            try:
                parsed = tomllib.loads(text)
            except tomllib.TOMLDecodeError as exc:
                errors.append(f"{rel}: invalid TOML ({exc})")
                continue
            project = parsed.get("project", {})
            raw_deps: list[str] = []
            if isinstance(project.get("dependencies"), list):
                raw_deps.extend(d for d in project["dependencies"] if isinstance(d, str))
            for opt_list in (project.get("optional-dependencies") or {}).values():
                if isinstance(opt_list, list):
                    raw_deps.extend(d for d in opt_list if isinstance(d, str))
            for grp_list in (parsed.get("dependency-groups") or {}).values():
                if isinstance(grp_list, list):
                    raw_deps.extend(d for d in grp_list if isinstance(d, str))
            for dep in raw_deps:
                try:
                    reqs.append(Requirement(dep))
                except InvalidRequirement:
                    continue
        else:
            for raw in split_lines_keepends(text):
                _, core, _, _ = _split_req_line(raw)
                if not core or core.startswith("#") or core.lower().startswith(_PIP_OPTION_PREFIXES):
                    continue
                try:
                    reqs.append(Requirement(core))
                except InvalidRequirement:
                    continue

        for req in reqs:
            if canonicalize_name(req.name) != sdk_canonical:
                continue
            if _needs_bump(req, target_range, target_sdk_resolved):
                errors.append(
                    f"{rel}: dependency `{req}` does not satisfy target `{spec.sdk_package}{spec.target_sdk_range}`"
                    + (f" / resolved `{target_sdk_resolved}`" if target_sdk_resolved else "")
                )

    return len(errors) == 0, errors
