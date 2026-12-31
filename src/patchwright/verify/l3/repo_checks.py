"""Checks beyond the planned calls: old usage left behind, clients, keys and responses."""

from __future__ import annotations

import ast
from pathlib import Path

from patchwright.patch.sync import _is_test_file
from patchwright.schemas import (
    ChangeSpec,
    ContractCheck,
    PatchPlan,
    PatchRole,
    RuleKind,
)
from patchwright.verify.l1_static import python_files
from patchwright.verify.l3.calls import _line_map_for, _load_source_files
from patchwright.verify.l3.common import _CLIENT_CTORS, make_check
from patchwright.verify.l3.global_key import (
    key_dependents,
    lost_settings,
    removed_global_keys,
    sets_global_key,
)
from patchwright.verify.l3.late_clients import (
    added_client_sdks,
    clients_without_the_key,
    newly_missing_clients,
)
from patchwright.verify.l3.leftovers import Leftover, find_leftovers
from patchwright.verify.l3.response import ResponseTracker
from patchwright.verify.l3.rewrites import unproven_rewrites
from patchwright.verify.l3.scopes import FileScopes
from patchwright.verify.l3.sites import (
    Occurrence,
)


def leftover_checks(
    spec: ChangeSpec,
    patched_repo: Path,
    files: dict[str, FileScopes] | None = None,
    matched: dict[str, Occurrence] | None = None,
    *,
    plan: PatchPlan,
) -> list[ContractCheck]:
    """Failed checks for old usage covered by the spec that the plan did not migrate, for
    calls that need a module-level API key the plan removes, and for clients added without it."""
    files = _load_source_files(patched_repo) if files is None else files
    planned = {occ.node for occ in (matched or {}).values() if occ.node}
    found = {(item.file, item.line): item for item in find_leftovers(files, spec, planned)}
    for rel, node, reason in key_dependents(files, removed_global_keys(spec, plan)):
        line, code = getattr(node, "lineno", 1), " ".join(ast.unparse(node).split())[:100]
        found.setdefault((rel, line), Leftover(rel, line, f"{reason}: `{code}`"))
    checks = [
        make_check(
            f"leftover:{item.file}:{item.line}", f"Old usage outside the plan: {item.detail}"
        )
        for item in sorted(found.values())
    ]
    checks += _keyless_client_checks(plan, patched_repo, files)
    for rel in python_files(patched_repo):
        if rel in files or _is_test_file(rel) or Path(rel).name == "conftest.py":
            continue
        if spec.sdk_package.encode() in (patched_repo / rel).read_bytes():
            detail = f"File uses {spec.sdk_package} but cannot be parsed, so it was not checked"
            checks.append(make_check(f"leftover:{rel}:1", detail))
    return checks


def _keyless_client_checks(
    plan: PatchPlan, repo: Path, files: dict[str, FileScopes]
) -> list[ContractCheck]:
    """Failed checks for clients the patch adds without the key that the original code sets."""
    originals = dict(files)
    added: list[tuple[str, int, str, str]] = []
    for rel in sorted(
        {
            p.file
            for p in plan.patches
            if p.role != PatchRole.TEST_MOCK and p.file.endswith((".py", ".pyi"))
        }
    ):
        versions = _before_and_after(plan, repo, rel)
        if isinstance(versions, str):
            continue  # every planned call in this file is reported as not located
        if rel in files:  # not test code
            originals[rel] = versions[0]
        added += [
            (rel, call.lineno, ast.unparse(call), sdk)
            for call, sdk in clients_without_the_key(*versions)
        ]
    key_files = {
        sdk: sorted(rel for rel, scopes in originals.items() if sets_global_key(scopes, sdk))
        for sdk in {sdk for *_, sdk in added}
    }
    return [
        make_check(
            f"client:{rel}:{line}",
            f"The patch adds `{code}` without the key that the original code sets in "
            f"{', '.join(key_files[sdk])}",
        )
        for rel, line, code, sdk in added
        if key_files[sdk]
    ]


def _missing_client_checks(plan: PatchPlan, repo: Path) -> list[ContractCheck]:
    """Failed checks for functions missing a late client or module settings ignored by a new client."""
    checks: list[ContractCheck] = []
    for rel in sorted(
        {
            p.file
            for p in plan.patches
            if p.role != PatchRole.TEST_MOCK and p.file.endswith((".py", ".pyi"))
        }
    ):
        versions = _before_and_after(plan, repo, rel)
        if isinstance(versions, str):
            continue  # every planned call in this file is reported as not located
        original, patched = versions
        checks += [
            make_check(
                f"client:{rel}:{line}",
                f"`{name}` may not exist yet when this function runs: the patch creates it, "
                "or first uses it, somewhere that does not always run before",
            )
            for line, name in newly_missing_clients(original, patched)
        ]
        for sdk in sorted(added_client_sdks(original, patched)):
            for target in lost_settings(patched, sdk):
                checks.append(
                    make_check(
                        f"client:{rel}:{target.lineno}",
                        f"`{ast.unparse(target)} = ...` stays on the module and is ignored by the new client",
                    )
                )
    return checks


def _before_and_after(plan: PatchPlan, repo: Path, rel: str) -> tuple[FileScopes, FileScopes] | str:
    """A patched file as it was before and as it is now, or why that cannot be told."""
    try:
        text = (repo / rel).read_bytes().decode("utf-8")
        patched = FileScopes(ast.parse(text), frozenset(_CLIENT_CTORS))
        line_map = _line_map_for(plan, rel, text)
        if line_map is None:
            return "the plan's diff does not fit the file"
        original = FileScopes(ast.parse(line_map.original_text()), frozenset(_CLIENT_CTORS))
    except (OSError, SyntaxError, ValueError) as exc:
        return str(exc)
    return original, patched


def _rewrite_checks(
    spec: ChangeSpec, plan: PatchPlan, repo: Path, matched: dict[str, Occurrence]
) -> list[ContractCheck]:
    """Failed checks for `r["x"]` -> `r.x` changes on something not proven to be a response."""
    if not any(r.kind == RuleKind.RESPONSE_ATTR_ACCESS for r in spec.deterministic_codemod_rule):
        return []
    checks: list[ContractCheck] = []
    for rel in sorted(
        {
            p.file
            for p in plan.patches
            if p.role != PatchRole.TEST_MOCK and p.file.endswith((".py", ".pyi"))
        }
    ):
        versions = _before_and_after(plan, repo, rel)
        if isinstance(versions, str):
            detail = f"Cannot check which response accesses were rewritten in {rel}: {versions}"
            checks.append(make_check(f"rewrite:{rel}:1", detail))
            continue
        planned = {(o.line, o.col) for o in matched.values() if o.file == rel and o.kind == "call"}
        unproven = unproven_rewrites(*versions, planned)
        for line, code in dict.fromkeys((node.lineno, ast.unparse(node)) for node in unproven):
            detail = (
                f"The patch rewrote a dict access to `{code}`, but this is not proven to be an "
                "SDK response in this function"
            )
            checks.append(make_check(f"rewrite:{rel}:{line}", detail))
    return checks


def _response_checks(
    spec: ChangeSpec, matched: dict[str, Occurrence], files: dict[str, FileScopes]
) -> list[ContractCheck]:
    """Failed checks for migrated calls whose response may still be used the old way."""
    if not any(r.kind == RuleKind.RESPONSE_ATTR_ACCESS for r in spec.deterministic_codemod_rule):
        return []
    sources: dict[str, list[ast.Call]] = {}
    for call_id, occ in matched.items():
        is_api_call = occ.kind == "call" and not occ.data["is_ctor"] and occ.file in files
        if is_api_call and isinstance(occ.node, ast.Call):
            sources[call_id] = [occ.node]
    if not sources:
        return []
    tracker = ResponseTracker(files, spec.sdk_package)
    if not tracker.problems([node for nodes in sources.values() for node in nodes]):
        return []
    return [
        make_check(call_id, problem)
        for call_id, nodes in sources.items()
        for problem in tracker.problems(nodes)
    ]
