"""Orchestrates Tier-A deterministic LibCST codemods across a repository."""

from __future__ import annotations

import ast
import difflib
from pathlib import Path

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

from patchwright.discovery import DiscoveryReport
from patchwright.patch.sync import find_paired_test_mock_spans
from patchwright.patch.tier_a_libcst.client_and_attr import (
    _extract_module_aliases,
    apply_client_and_attr_rules,
)
from patchwright.patch.tier_a_libcst.imports import RenameImportTransformer
from patchwright.patch.tier_a_libcst.kwargs_and_literals import KwargAndLiteralTransformer
from patchwright.patch.tier_a_libcst.response_access import ResponseAttrAccessTransformer
from patchwright.schemas import (
    AuthorizedSpan,
    CallSiteEvidence,
    ChangeSpec,
    FilePatch,
    PatchPlan,
    PatchRole,
    RuleKind,
)

AUTO_PR_CONFIDENCE_THRESHOLD = 0.80


def _collect_line_positions(tree: cst.Module) -> dict[cst.CSTNode, int]:
    wrapper = MetadataWrapper(tree, unsafe_skip_copy=True)
    pos_map = wrapper.resolve(PositionProvider)
    return {node: pos.start.line for node, pos in pos_map.items()}


def _has_cross_module_global_config(
    rel_file: str,
    sdk_package: str,
    discovery: DiscoveryReport,
) -> bool:
    """Return True if another module mutates global SDK auth/config."""
    return any(
        cfg.sdk == sdk_package and cfg.file != rel_file
        for cfg in discovery.global_sdk_configs
    )


def _unified_diff(rel_path: str, before: str, after: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )
    return "".join(diff_lines)


def build_tier_a_patch_plan(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    discovery: DiscoveryReport,
    plan_id: str = "tier-a-plan",
) -> PatchPlan:
    """
    Generate lossless Tier-A LibCST patches for deterministic call sites.

    Sites with raw_http, unresolved dynamic kwargs, low confidence (<0.80), or
    unsatisfied cross-module preconditions are placed into skipped_call_ids for
    Tier-B synthesis or Guided Issue routing.
    """
    root = repo_root.resolve()
    spec_rule_ids = {r.rule_id for r in spec.deterministic_codemod_rule}
    relevant_sites = [
        site
        for site in discovery.call_sites
        if set(site.rule_ids) & spec_rule_ids
    ]

    by_file: dict[str, list[CallSiteEvidence]] = {}
    skipped_ids: list[str] = []
    handled_ids: list[str] = []
    handled_sites: list[CallSiteEvidence] = []

    for site in relevant_sites:
        if (
            site.raw_http
            or (site.is_dynamic_kwargs and not site.dynamic_trace_resolved)
            or site.confidence < AUTO_PR_CONFIDENCE_THRESHOLD
        ):
            skipped_ids.append(site.call_id)
            continue
        if (
            any(
                r.kind == RuleKind.RENAME_ATTR_PATH
                and (
                    "no_cross_module_global_openai_config" in r.preconditions
                    or "no_cross_module_global_stripe_config" in r.preconditions
                )
                for r in spec.deterministic_codemod_rule
                if r.rule_id in site.rule_ids
            )
            and _has_cross_module_global_config(site.span.file, spec.sdk_package, discovery)
        ):
            skipped_ids.append(site.call_id)
            continue
        by_file.setdefault(site.span.file, []).append(site)

    patches: list[FilePatch] = []
    authorized_spans: list[AuthorizedSpan] = []
    rules = spec.deterministic_codemod_rule

    for rel_file, sites in sorted(by_file.items()):
        fpath = root / rel_file
        if not fpath.is_file():
            skipped_ids.extend(s.call_id for s in sites)
            continue
        original_text = fpath.read_text(encoding="utf-8")
        try:
            module = cst.parse_module(original_text)
        except cst.ParserSyntaxError:
            skipped_ids.extend(s.call_id for s in sites)
            continue

        active_rule_ids = {rid for s in sites for rid in s.rule_ids}
        target_lines = {s.span.start_line for s in sites}

        # 1. RENAME_IMPORT
        import_rules = [
            r for r in rules if r.kind == RuleKind.RENAME_IMPORT and r.rule_id in active_rule_ids
        ]
        if import_rules:
            imp_tx = RenameImportTransformer(import_rules)
            module = module.visit(imp_tx)

        # 2. RENAME_ATTR_PATH + GLOBAL_TO_CLIENT
        attr_rules = [
            r
            for r in rules
            if r.kind == RuleKind.RENAME_ATTR_PATH and r.rule_id in active_rule_ids
        ]
        global_rules = [
            r
            for r in rules
            if r.kind == RuleKind.GLOBAL_TO_CLIENT and r.rule_id in active_rule_ids
        ]
        if attr_rules or global_rules:
            positions = _collect_line_positions(module)
            module, _ = apply_client_and_attr_rules(
                module,
                attr_rules=attr_rules,
                global_rules=global_rules,
                line_positions=positions,
                target_lines=target_lines,
            )

        # 3. RENAME_KWARG + REPLACE_LITERAL + REPLACE_API_VERSION_PIN
        kw_rules = [
            r
            for r in rules
            if r.kind
            in {
                RuleKind.RENAME_KWARG,
                RuleKind.REPLACE_LITERAL,
                RuleKind.REPLACE_API_VERSION_PIN,
            }
            and r.rule_id in active_rule_ids
        ]
        if kw_rules:
            positions = _collect_line_positions(module)
            aliases, _ = _extract_module_aliases(module)
            kw_tx = KwargAndLiteralTransformer(
                kw_rules,
                target_lines=None if (attr_rules or global_rules) else target_lines,
                line_positions=positions,
                aliases=aliases,
            )
            module = module.visit(kw_tx)

        # 4. RESPONSE_ATTR_ACCESS
        resp_rules = [
            r
            for r in rules
            if r.kind == RuleKind.RESPONSE_ATTR_ACCESS and r.rule_id in active_rule_ids
        ]
        if resp_rules:
            resp_tx = ResponseAttrAccessTransformer()
            module = module.visit(resp_tx)

        new_text = module.code
        if new_text == original_text:
            skipped_ids.extend(s.call_id for s in sites)
            continue

        # Validate syntactic integrity before emitting patch
        ast.parse(new_text)
        diff = _unified_diff(rel_file, original_text, new_text)
        patches.append(
            FilePatch(
                file=rel_file,
                kind="libcst_transform",
                rule_id=",".join(sorted(active_rule_ids)),
                hunks=[diff],
                role=PatchRole.CALL_SITE,
                tier="A_deterministic",
            )
        )
        handled_ids.extend(s.call_id for s in sites)
        handled_sites.extend(sites)
        for s in sites:
            authorized_spans.append(
                AuthorizedSpan(
                    file=s.span.file,
                    start_line=max(1, s.span.start_line - 15),
                    end_line=s.span.end_line + 15,
                    role=PatchRole.CALL_SITE,
                    source_reason="call_site_window",
                )
            )
            authorized_spans.extend(discovery.dynamic_origin_spans.get(s.call_id, []))

    if patches:
        authorized_spans.extend(find_paired_test_mock_spans(root, spec))

    return PatchPlan(
        plan_id=plan_id,
        spec_id=spec.spec_id,
        call_ids=handled_ids,
        authorized_spans=authorized_spans,
        patches=patches,
        skipped_call_ids=skipped_ids,
        call_site_evidence=handled_sites,
        token_budget_in=0,
        token_budget_out=0,
    )
