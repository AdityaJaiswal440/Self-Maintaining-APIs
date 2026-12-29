"""Deterministic-first blast-radius classifier and Guided Issue context builder (Section 6.3)."""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from patchwright.discovery import DiscoveryReport
from patchwright.schemas import (
    BlastClass,
    BlastRadiusAssessment,
    CallSiteEvidence,
    ChangeSpec,
    CrossBoundarySignal,
    RuleKind,
)
from patchwright.scoping.evaluator import ApplicabilityStatus, ScopingDecision

AUTO_PR_CONFIDENCE_FLOOR = 0.80
LLM_TIEBREAKER_CONFIDENCE_FLOOR = 0.90

_IGNORE_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
    "dist",
    "build",
    "__pycache__",
})

_FRONTEND_EXTS = frozenset({".js", ".ts", ".jsx", ".tsx", ".html", ".jinja", ".jinja2", ".j2"})
_SIGNAL_ALIAS_TO_KIND: dict[str, str] = {
    "webhook": "webhook",
    "webhook_handler": "webhook",
    "frontend": "frontend",
    "tok_literal_in_js": "frontend",
    "db": "db",
    "charge_id_column": "db",
    "business_logic": "business_logic",
}

_WEBHOOK_PATTERNS = (
    re.compile(r"stripe\.Webhook\.construct_event|\bconstruct_event\b"),
    re.compile(r"""['"][^'"]*/webhook[^'"]*['"]"""),
    re.compile(
        r"""['"](?:charge\.succeeded|payment_intent\.succeeded|payment_intent\.requires_action)['"]"""
    ),
)
_FRONTEND_PATTERNS = (
    re.compile(r"""['"]tok_[A-Za-z0-9_]*['"]|\btok_"""),
    re.compile(r"\bstripe\.createToken\s*\(|\bStripe\s*\(|\belements\s*\("),
    re.compile(r"\bnew\s+OpenAI\s*\(|api\.openai\.com"),
)
_DB_PATTERNS = (
    re.compile(r"\bcharge_id\b|\bstripe_charge(?:_id)?\b"),
    re.compile(r"""['"]ch_[A-Za-z0-9]+['"]"""),
)
_BUSINESS_LOGIC_PATTERN = re.compile(
    r"""status\s*==\s*['"](?:succeeded|requires_action)['"]|charges\.data"""
)


TieBreakerFn = Callable[[ChangeSpec, list[CallSiteEvidence], list[CrossBoundarySignal]], BlastRadiusAssessment | None]


def _iter_repo_all_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for cur_root, dirs, filenames in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".patchwright"))
        for fname in sorted(filenames):
            files.append(Path(cur_root) / fname)
    return files


def scan_repo_cross_boundary_signals(
    repo_root: Path,
    matched_sites: list[CallSiteEvidence],
) -> list[CrossBoundarySignal]:
    """Scan the repository deterministically for webhook, frontend, DB, and logic coupling."""
    root = repo_root.resolve()
    signals: list[CrossBoundarySignal] = []
    seen: set[tuple[str, str | None, int | None, str]] = set()

    def _add(kind: str, evidence: str, rel: str | None, line: int | None) -> None:
        key = (kind, rel, line, evidence)
        if key not in seen:
            seen.add(key)
            signals.append(
                CrossBoundarySignal(
                    kind=kind,  # type: ignore[arg-type]
                    evidence=evidence,
                    file=rel,
                    line=line,
                )
            )

    matched_by_file: dict[str, list[CallSiteEvidence]] = {}
    for site in matched_sites:
        matched_by_file.setdefault(site.span.file, []).append(site)

    for fpath in _iter_repo_all_files(root):
        rel = fpath.relative_to(root).as_posix()
        suffix = fpath.suffix.lower()
        if suffix not in {".py", ".sql", *_FRONTEND_EXTS}:
            continue
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()

        if suffix in _FRONTEND_EXTS:
            for idx, line_txt in enumerate(lines, 1):
                if any(pat.search(line_txt) for pat in _FRONTEND_PATTERNS):
                    _add("frontend", line_txt.strip()[:160], rel, idx)
                    break

        if suffix in {".py", ".sql"}:
            is_db_file = (
                suffix == ".sql"
                or "model" in rel.lower()
                or "migration" in rel.lower()
                or "schema" in rel.lower()
                or "Column(" in text
                or "models.Model" in text
            )
            for idx, line_txt in enumerate(lines, 1):
                if suffix == ".py" and any(pat.search(line_txt) for pat in _WEBHOOK_PATTERNS):
                    _add("webhook", line_txt.strip()[:160], rel, idx)
                if (is_db_file or "ch_" in line_txt or "charge_id" in line_txt) and any(
                    pat.search(line_txt) for pat in _DB_PATTERNS
                ):
                    _add("db", line_txt.strip()[:160], rel, idx)

        if suffix == ".py" and rel in matched_by_file:
            site_lines = [s.span.start_line for s in matched_by_file[rel]]
            for idx, line_txt in enumerate(lines, 1):
                if any(abs(idx - sl) <= 40 for sl in site_lines) and _BUSINESS_LOGIC_PATTERN.search(
                    line_txt
                ):
                    _add("business_logic", line_txt.strip()[:160], rel, idx)

    return signals


def _has_dynamic_untraceable_literal(
    repo_root: Path, spec: ChangeSpec, site: CallSiteEvidence
) -> bool:
    """Detect untraceable dynamic `model=` expression on REPLACE_LITERAL sites (O10)."""
    literal_rules = {
        r.rule_id
        for r in spec.deterministic_codemod_rule
        if r.kind == RuleKind.REPLACE_LITERAL and r.rule_id in site.rule_ids
    }
    if not literal_rules:
        return False
    fpath = repo_root / site.span.file
    if not fpath.is_file():
        return False
    try:
        tree = ast.parse(fpath.read_text(encoding="utf-8"))
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.lineno == site.span.start_line:
            for kw in node.keywords:
                if kw.arg == "model" and not (
                    isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
                ):
                    return True
    return False


def _has_cross_module_global_blocker(spec: ChangeSpec, discovery: DiscoveryReport, site: CallSiteEvidence) -> bool:
    rules = [
        r
        for r in spec.deterministic_codemod_rule
        if r.rule_id in site.rule_ids
        and (
            "no_cross_module_global_openai_config" in r.preconditions
            or "no_cross_module_global_stripe_config" in r.preconditions
        )
    ]
    if not rules:
        return False
    return any(
        cfg.sdk == spec.sdk_package and cfg.file != site.span.file
        for cfg in discovery.global_sdk_configs
    )


def classify_blast_radius(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    discovery: DiscoveryReport,
    scoping_decision: ScopingDecision | None = None,
    tie_breaker: TieBreakerFn | None = None,
) -> BlastRadiusAssessment:
    """
    Evaluate Auto-PR eligibility vs Guided Issue suppression (Section 6.3).

    Order of precedence (first match wins):
      1. SKIP_NOT_APPLICABLE (scoping unaffected or 0 matched call sites)
      2. Spec-level unconditional suppress (`cross_boundary: true` or `NEVER_AUTOAPPLY`)
      3. Deterministic blocking signals & confidence/scoping escalations
      4. Optional LLM tie-breaker (only if `conditional: true`)
      5. AUTO_PR_SAFE
    """
    spec_rule_ids = {r.rule_id for r in spec.deterministic_codemod_rule}
    matched_sites = [c for c in discovery.call_sites if set(c.rule_ids) & spec_rule_ids]

    # 1. Not applicable / zero call sites
    if (
        scoping_decision is not None
        and scoping_decision.status == ApplicabilityStatus.SKIP_NOT_APPLICABLE
    ) or not matched_sites:
        return BlastRadiusAssessment(
            verdict=BlastClass.SKIP_NOT_APPLICABLE,
            signals=[],
            decided_by="spec",
            rationale="Spec is outside applicability bounds or matched 0 call sites.",
        )

    # 2. Spec-level unconditional suppress (0 tokens)
    never_autoapply = any(
        "NEVER_AUTOAPPLY" in rule.preconditions
        for rule in spec.deterministic_codemod_rule
    )
    if spec.blast_radius_hints.cross_boundary or never_autoapply:
        coupled = ", ".join(spec.blast_radius_hints.coupled_surfaces) or "cross_boundary"
        return BlastRadiusAssessment(
            verdict=BlastClass.GUIDED_ISSUE_ONLY,
            signals=[
                CrossBoundarySignal(
                    kind="spec_flag",
                    evidence=f"cross_boundary={spec.blast_radius_hints.cross_boundary}, "
                    f"never_autoapply={never_autoapply}, surfaces=[{coupled}]",
                )
            ],
            decided_by="spec",
            rationale=spec.blast_radius_hints.note
            or "Spec marks migration cross-boundary / NEVER_AUTOAPPLY; Auto-PR suppressed.",
        )

    # 3. Repo-signal & discovery/scoping heuristics (escalate-only)
    root = repo_root.resolve()
    repo_signals = scan_repo_cross_boundary_signals(root, matched_sites)
    escalate_kinds = {
        _SIGNAL_ALIAS_TO_KIND.get(s.lower(), s.lower())
        for s in spec.blast_radius_hints.escalate_if_repo_signals
    }
    matched_repo_signals = [
        sig
        for sig in repo_signals
        if sig.kind in escalate_kinds or sig.kind == "business_logic"
    ]
    if matched_repo_signals:
        return BlastRadiusAssessment(
            verdict=BlastClass.GUIDED_ISSUE_ONLY,
            signals=matched_repo_signals,
            decided_by="heuristic",
            rationale="Cross-boundary repository coupling detected; routing to Guided Issue.",
        )

    # Check scoping uncertainty
    if scoping_decision is not None and scoping_decision.status == ApplicabilityStatus.UNCERTAIN:
        return BlastRadiusAssessment(
            verdict=BlastClass.GUIDED_ISSUE_ONLY,
            signals=[
                CrossBoundarySignal(
                    kind="spec_flag",
                    evidence=f"Uncertain dependency/pin scope: {scoping_decision.reason}",
                )
            ],
            decided_by="heuristic",
            rationale=f"Dependency scope is uncertain ({scoping_decision.reason}); routing to Guided Issue.",
        )

    # Check raw HTTP, untraceable dynamic literal, low confidence, cross-module global auth
    escalation_signals: list[CrossBoundarySignal] = []
    for site in matched_sites:
        if site.raw_http:
            escalation_signals.append(
                CrossBoundarySignal(
                    kind="business_logic",
                    evidence=f"Raw HTTP call ({site.symbol_path}) requires manual/Tier-B review.",
                    file=site.span.file,
                    line=site.span.start_line,
                )
            )
        elif _has_dynamic_untraceable_literal(root, spec, site):
            escalation_signals.append(
                CrossBoundarySignal(
                    kind="business_logic",
                    evidence=f"Dynamic untraceable model argument at {site.symbol_path}.",
                    file=site.span.file,
                    line=site.span.start_line,
                )
            )
        elif site.is_dynamic_kwargs and not site.dynamic_trace_resolved:
            escalation_signals.append(
                CrossBoundarySignal(
                    kind="business_logic",
                    evidence=f"Unresolved dynamic **kwargs at {site.symbol_path}.",
                    file=site.span.file,
                    line=site.span.start_line,
                )
            )
        elif site.confidence < AUTO_PR_CONFIDENCE_FLOOR:
            escalation_signals.append(
                CrossBoundarySignal(
                    kind="business_logic",
                    evidence=f"Confidence {site.confidence:.2f} below Auto-PR floor ({AUTO_PR_CONFIDENCE_FLOOR:.2f}).",
                    file=site.span.file,
                    line=site.span.start_line,
                )
            )
        elif _has_cross_module_global_blocker(spec, discovery, site):
            escalation_signals.append(
                CrossBoundarySignal(
                    kind="business_logic",
                    evidence="Cross-module global SDK auth/config prevents safe single-file client instantiation.",
                    file=site.span.file,
                    line=site.span.start_line,
                )
            )

    if escalation_signals:
        return BlastRadiusAssessment(
            verdict=BlastClass.GUIDED_ISSUE_ONLY,
            signals=escalation_signals,
            decided_by="heuristic",
            rationale="One or more call sites failed Auto-PR confidence/determinism gates.",
        )

    # 4. Conditional tie-breaker (only when spec declares conditional=True)
    if spec.blast_radius_hints.conditional:
        if tie_breaker is not None:
            try:
                tb_res = tie_breaker(spec, matched_sites, repo_signals)
            except (ValidationError, ValueError, RuntimeError, TypeError, OSError):
                tb_res = None
            if (
                tb_res is not None
                and tb_res.verdict == BlastClass.AUTO_PR_SAFE
                and tb_res.llm_confidence is not None
                and tb_res.llm_confidence >= LLM_TIEBREAKER_CONFIDENCE_FLOOR
            ):
                return tb_res
        return BlastRadiusAssessment(
            verdict=BlastClass.GUIDED_ISSUE_ONLY,
            signals=repo_signals
            or [
                CrossBoundarySignal(
                    kind="spec_flag",
                    evidence="Spec flagged conditional=true without >=0.90 tie-breaker clearance.",
                )
            ],
            decided_by="llm_tiebreak" if tie_breaker else "heuristic",
            rationale="Conditional blast-radius gate did not reach >=0.90 confidence; routing to Guided Issue.",
        )

    # 5. Safe for Auto-PR
    return BlastRadiusAssessment(
        verdict=BlastClass.AUTO_PR_SAFE,
        signals=[],
        decided_by="heuristic",
        rationale="All matched call sites are self-contained and meet Auto-PR confidence/scope gates.",
    )


def build_migration_scaffold(spec: ChangeSpec) -> str:
    """Build deterministic before/after migration scaffold strictly from the ChangeSpec."""
    lines: list[str] = []
    for rule in spec.deterministic_codemod_rule:
        new_sym = rule.new_symbol or rule.match_symbol
        lines.append(f"# {rule.rule_id} ({rule.kind.value})")
        if rule.kind == RuleKind.REPLACE_LITERAL:
            pairs = list(rule.kwarg_map.items())
            if pairs:
                for old_val, new_val in pairs:
                    lines.append(f'- {rule.match_symbol}(model="{old_val}", ...)')
                    lines.append(f'+ {rule.match_symbol}(model="{new_val}", ...)')
            else:
                lines.append(f'- {rule.match_symbol}(model="<old>", ...)')
                lines.append(f'+ {rule.match_symbol}(model="{new_sym}", ...)')
        elif rule.kind == RuleKind.REPLACE_API_VERSION_PIN:
            if "." in rule.match_symbol:
                lines.append(f'- {rule.match_symbol} = "<pinned>"')
                lines.append(f'+ {rule.match_symbol} = "{new_sym}"')
            else:
                lines.append(f'- {rule.match_symbol}: "<pinned>"')
                lines.append(f'+ {rule.match_symbol}: "{new_sym}"')
        elif rule.kwarg_map:
            old_args = ", ".join(f"{k}=..." for k in rule.kwarg_map)
            new_args = ", ".join(f"{v}=..." for v in rule.kwarg_map.values())
            lines.append(f"- {rule.match_symbol}({old_args})")
            lines.append(f"+ {new_sym}({new_args})")
        else:
            lines.append(f"- {rule.match_symbol}")
            lines.append(f"+ {new_sym}")
    if spec.contract_schema_delta and spec.contract_schema_delta.added_required_request_params:
        req = ", ".join(spec.contract_schema_delta.added_required_request_params)
        lines.append(f"# Added required params: {req}")
    if spec.blast_radius_hints.note:
        lines.append(f"# Note: {spec.blast_radius_hints.note}")
    return "\n".join(lines) if lines else f"# Follow official migration guide for {spec.spec_id}"
