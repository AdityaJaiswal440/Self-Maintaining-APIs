"""Strict Pydantic v2 data contracts for Patchwright."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    """Base contract rejecting unknown fields and mutability."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------- Enums ----------
class Vendor(str, Enum):
    STRIPE = "stripe"
    OPENAI = "openai"


class Severity(str, Enum):
    MANDATORY_BREAKING = "mandatory_breaking"  # outage prevention -> Auto-PR eligible
    OPTIONAL_FEATURE = "optional_feature"  # digest only, never an Auto-PR


class RuleKind(str, Enum):
    RENAME_KWARG = "rename_kwarg"
    RENAME_ATTR_PATH = "rename_attr_path"
    RENAME_IMPORT = "rename_import"
    GLOBAL_TO_CLIENT = "global_to_client"
    REPLACE_LITERAL = "replace_literal"
    REPLACE_API_VERSION_PIN = "replace_api_version_pin"
    RESPONSE_ATTR_ACCESS = "response_attr_access"


class BlastClass(str, Enum):
    AUTO_PR_SAFE = "AUTO_PR_SAFE"
    GUIDED_ISSUE_ONLY = "GUIDED_ISSUE_ONLY"
    SKIP_NOT_APPLICABLE = "SKIP_NOT_APPLICABLE"


class PatchRole(str, Enum):
    CALL_SITE = "call_site"
    TYPE_ANNOTATION = "type_annotation"
    WRAPPER_SIGNATURE = "wrapper_signature"
    TEST_MOCK = "test_mock"


class ToolStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BASE_BROKEN = "BASE_BROKEN"
    TIMEOUT = "TIMEOUT"
    SKIPPED = "SKIPPED"


class PipelineState(str, Enum):
    """Deterministic orchestrator states persisted to runs/<id>/state.jsonl."""

    INIT = "INIT"
    CHANGESPEC_LOADED = "CHANGESPEC_LOADED"
    DIGEST_ISSUE = "DIGEST_ISSUE"
    VERSION_SCOPED = "VERSION_SCOPED"
    SKIPPED_NOT_APPLICABLE = "SKIPPED_NOT_APPLICABLE"
    CALLSITES_DISCOVERED = "CALLSITES_DISCOVERED"
    BLAST_RADIUS_EVALUATED = "BLAST_RADIUS_EVALUATED"
    GUIDED_ISSUE = "GUIDED_ISSUE"
    PATCH_PLAN_BUILT = "PATCH_PLAN_BUILT"
    PATCH_APPLIED = "PATCH_APPLIED"
    VERIFY_L1 = "VERIFY_L1"
    VERIFY_L2 = "VERIFY_L2"
    VERIFY_L3 = "VERIFY_L3"
    REPAIR_LOOP = "REPAIR_LOOP"
    PR_OPENED = "PR_OPENED"
    PR_DRAFT_OPENED = "PR_DRAFT_OPENED"
    FAIL_CLOSED_ABORT = "FAIL_CLOSED_ABORT"


# ---------- ChangeSpec ----------
_PIN_EXPR_RE = re.compile(r"^(<=|>=|<|>|==)\s*(\d{4}-\d{2}-\d{2}|\d+(?:\.\d+)*)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ApiVersionPin(Strict):
    """API version pin constraint (supports ISO-8601 dates or numeric versions)."""

    header: str
    affected_if: str
    replace_with: str | None = None

    @field_validator("affected_if")
    @classmethod
    def validate_pin_expr(cls, v: str) -> str:
        stripped = v.strip()
        m = _PIN_EXPR_RE.match(stripped)
        if not m:
            raise ValueError(f"Invalid ApiVersionPin comparator: {v!r}")
        rhs = m.group(2)
        if "-" in rhs:
            date.fromisoformat(rhs)  # validates calendar date e.g. rejects 2024-02-30
        return stripped


class BlastRadiusHints(Strict):
    """Spec-level blast-radius metadata controlling Auto-PR suppression."""

    cross_boundary: bool = False
    conditional: bool = False
    coupled_surfaces: list[Literal["frontend", "webhook", "db", "business_logic"]] = Field(
        default_factory=list
    )
    escalate_if_repo_signals: list[str] = Field(default_factory=list)
    note: str = ""


class CodemodRule(Strict):
    """Deterministic or residual rule targeting one SDK symbol or pattern."""

    rule_id: str
    kind: RuleKind
    match_symbol: str
    new_symbol: str | None = None
    kwarg_map: dict[str, str] = Field(default_factory=dict)
    drop_kwargs: list[str] = Field(default_factory=list)
    preconditions: list[str] = Field(default_factory=list)
    paired_test_rewrites: bool = False


class ContractSchemaDelta(Strict):
    """REST contract diff and trimmed $ref-flattened JSON Schema embedded at compile time."""

    openapi_operation_id: str | None = None
    http_method: str | None = None
    path: str | None = None
    removed_request_params: list[str] = Field(default_factory=list)
    added_required_request_params: list[str] = Field(default_factory=list)
    renamed_request_params: dict[str, str] = Field(default_factory=dict)
    request_body_schema: dict[str, Any] | None = None
    oasdiff_report_sha256: str | None = None


class ChangeSpec(Strict):
    """Normalized, checksummed upstream API change specification."""

    spec_id: str
    schema_version: Literal["1"] = "1"
    vendor: Vendor
    sdk_package: str
    title: str
    severity: Severity
    affected_sdk_range: str
    target_sdk_range: str
    pinned_api_versions: list[ApiVersionPin] = Field(default_factory=list)
    deprecation_date: date | None = None
    sunset_date: date | None = None
    blast_radius_hints: BlastRadiusHints = Field(default_factory=BlastRadiusHints)
    deterministic_codemod_rule: list[CodemodRule] = Field(default_factory=list)
    contract_schema_delta: ContractSchemaDelta | None = None
    nondeterministic_behavior: bool = False
    source_urls: list[str] = Field(default_factory=list)
    bundle_sha256: str | None = None
    signature_b64: str | None = None

    @field_validator("affected_sdk_range", "target_sdk_range")
    @classmethod
    def validate_pep440_range(cls, v: str) -> str:
        try:
            SpecifierSet(v)
        except InvalidSpecifier as exc:
            raise ValueError(f"Invalid PEP 440 specifier {v!r}: {exc}") from exc
        return v

    @model_validator(mode="after")
    def mandatory_needs_rules_or_hint(self) -> ChangeSpec:
        if (
            self.severity == Severity.MANDATORY_BREAKING
            and not self.deterministic_codemod_rule
            and not self.blast_radius_hints.cross_boundary
        ):
            raise ValueError(
                "mandatory_breaking ChangeSpec must declare at least one CodemodRule "
                "or blast_radius_hints.cross_boundary=True"
            )
        return self


# ---------- Repo snapshot ----------
class DetectedSdk(Strict):
    """SDK dependency detected from a lockfile or manifest."""

    package: str
    declared_spec: str | None = None
    resolved_version: str | None = None
    source_file: str
    source_kind: Literal["lockfile", "manifest", "none"]


class DetectedApiPin(Strict):
    """Pinned vendor API version detected in source code or configuration."""

    header: str
    value: str
    file: str
    line: int = Field(ge=1)


class RepoDependencySnapshot(Strict):
    """Read-only inventory of dependencies, API pins, and test config."""

    repo_sha: str
    python_targets: list[str] = Field(default_factory=list)
    sdks: list[DetectedSdk] = Field(default_factory=list)
    api_pins: list[DetectedApiPin] = Field(default_factory=list)
    has_pytest: bool = False
    test_command: str | None = None
    notes: list[str] = Field(default_factory=list)


# ---------- Discovery ----------
class Span(Strict):
    """Source location span within a file."""

    file: str
    start_line: int = Field(ge=1)
    start_col: int = Field(ge=0)
    end_line: int = Field(ge=1)
    end_col: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_order(self) -> Span:
        if self.end_line < self.start_line:
            raise ValueError("Span end_line cannot be less than start_line")
        return self


class AuthorizedSpan(Strict):
    """Explicit file/line bounds authorized for Tier-B LLM edits."""

    file: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    role: PatchRole
    source_reason: str

    @model_validator(mode="after")
    def validate_order(self) -> AuthorizedSpan:
        if self.end_line < self.start_line:
            raise ValueError("AuthorizedSpan end_line cannot be less than start_line")
        return self


def compute_call_id(file: str, start_line: int, start_col: int, symbol: str) -> str:
    """Compute collision-resistant deterministic call site ID including column offset."""
    payload = f"{file}:{start_line}:{start_col}:{symbol}".encode()
    return hashlib.sha1(payload).hexdigest()


class CallSiteEvidence(Strict):
    """Discovered API call site with alias, wrapper, and kwarg provenance."""

    call_id: str
    span: Span
    symbol_path: str
    raw_symbol_text: str
    wrapper_chain: list[str] = Field(default_factory=list)
    is_dynamic_kwargs: bool = False
    dynamic_trace_resolved: bool = True
    raw_http: bool = False
    kwargs_literal: list[str] = Field(default_factory=list)
    kwargs_dynamic_names: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    rule_ids: list[str] = Field(default_factory=list)


# ---------- Blast radius ----------
class CrossBoundarySignal(Strict):
    """Evidence of cross-boundary coupling detected in the repository or spec."""

    kind: Literal["frontend", "webhook", "db", "business_logic", "spec_flag"]
    evidence: str
    file: str | None = None
    line: int | None = None


class BlastRadiusAssessment(Strict):
    """Classification deciding Auto-PR eligibility vs. Guided Issue suppression."""

    verdict: BlastClass
    signals: list[CrossBoundarySignal] = Field(default_factory=list)
    decided_by: Literal["spec", "heuristic", "llm_tiebreak"]
    llm_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    rationale: str


# ---------- Patch plan ----------
class StructuredEdit(Strict):
    """Single bounded edit emitted by Tier-B LLM and verified by hash & span."""

    file: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    old_text_sha256: str
    new_text: str
    reason: str
    role: PatchRole

    @field_validator("old_text_sha256")
    @classmethod
    def validate_sha256(cls, v: str) -> str:
        if not _SHA256_RE.match(v):
            raise ValueError("old_text_sha256 must be a 64-char lowercase hex SHA-256")
        return v

    @model_validator(mode="after")
    def validate_order(self) -> StructuredEdit:
        if self.end_line < self.start_line:
            raise ValueError("StructuredEdit end_line cannot be less than start_line")
        return self


class StructuredEditList(Strict):
    """Instructor response schema for Tier-B LLM synthesis."""

    edits: list[StructuredEdit]


class FilePatch(Strict):
    """Recorded patch for a single file and role."""

    file: str
    kind: Literal["libcst_transform", "unified_diff_hunk", "structured_edit"]
    rule_id: str | None = None
    hunks: list[str] = Field(default_factory=list)
    edits: list[StructuredEdit] = Field(default_factory=list)
    role: PatchRole
    tier: Literal["A_deterministic", "B_llm"]


class PatchPlan(Strict):
    """Complete patch bundle and explicit edit authorizations for one migration."""

    plan_id: str
    spec_id: str
    call_ids: list[str]
    authorized_spans: list[AuthorizedSpan] = Field(default_factory=list)
    patches: list[FilePatch] = Field(default_factory=list)
    skipped_call_ids: list[str] = Field(default_factory=list)
    # Where each planned call site was BEFORE patching. L3 needs this to match every ID in
    # `call_ids` to a real post-patch call; without it a planned ID cannot be verified.
    call_site_evidence: list[CallSiteEvidence] = Field(default_factory=list)
    token_budget_in: int = Field(ge=0)
    token_budget_out: int = Field(ge=0)


# ---------- Verification ----------
class ToolResult(Strict):
    """Structured result from an L1 or L2 verification tool."""

    tool: str
    status: ToolStatus
    ok: bool
    new_errors: int = 0
    summary: str = ""
    log_path: str | None = None


class StaleMockDiagnosis(Strict):
    """Diagnosis separating real regressions from stale mock assertions."""

    classification: Literal["NONE", "STALE_MOCK", "CODE_BROKEN", "AMBIGUOUS"]
    failing_tests: list[str] = Field(default_factory=list)
    stale_assertions: list[Span] = Field(default_factory=list)
    explanation: str = ""


class ContractCheck(Strict):
    """Single L3 contract check result for a call site."""

    call_id: str
    method: Literal[
        "sdk_signature",
        "typed_dict_params",
        "openapi_request",
        "recorded_http",
        "sandbox_live",
    ]
    ok: bool
    detail: str = ""


class EvalHookResult(Strict):
    """Outcome of .patchwright/evals.yaml on nondeterministic migrations."""

    status: Literal["NOT_APPLICABLE", "UNVERIFIED", "PASSED", "REGRESSION"]
    cases_run: int = 0
    cases_regressed: int = 0
    notes: str = ""


class VerificationReport(Strict):
    """Full 3-layer verification verdict gating PR vs. Draft PR vs. Fail-Closed."""

    base_sdk_resolved: str | None = None
    target_sdk_resolved: str | None = None
    l1_ruff: ToolResult
    l1_types: ToolResult
    l2_base_tests: ToolResult
    l2_patched_tests: ToolResult
    l2_stale_mock: StaleMockDiagnosis
    l3_checks: list[ContractCheck] = Field(default_factory=list)
    l3_uncovered_call_ids: list[str] = Field(default_factory=list)
    nondeterminism_eval: EvalHookResult
    verdict: Literal["PASS", "PASS_DRAFT_ONLY", "FAIL_CLOSED"]
    verdict_reasons: list[str] = Field(default_factory=list)
    created_at: datetime


class MigrationResult(Strict):
    """Engine -> verification hand-off for one candidate migration worktree."""

    base_repo: Path
    patched_repo: Path
    spec: ChangeSpec
    plan: PatchPlan
