"""Pydantic contracts from ARCHITECTURE.md Section 5 (only those verification needs so far)."""

from __future__ import annotations

import re
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------- Enums ----------
class Vendor(str, Enum):
    STRIPE = "stripe"
    OPENAI = "openai"


class Severity(str, Enum):
    MANDATORY_BREAKING = "mandatory_breaking"
    OPTIONAL_FEATURE = "optional_feature"


class RuleKind(str, Enum):
    RENAME_KWARG = "rename_kwarg"
    RENAME_ATTR_PATH = "rename_attr_path"
    RENAME_IMPORT = "rename_import"
    GLOBAL_TO_CLIENT = "global_to_client"
    REPLACE_LITERAL = "replace_literal"
    REPLACE_API_VERSION_PIN = "replace_api_version_pin"
    RESPONSE_ATTR_ACCESS = "response_attr_access"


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


# ---------- ChangeSpec ----------
_PIN_EXPR_RE = re.compile(r"^(<=|>=|<|>|==)\s*(\d{4}-\d{2}-\d{2}|\d+(?:\.\d+)*)$")


class ApiVersionPin(Strict):
    header: str
    affected_if: str
    replace_with: str | None = None

    @field_validator("affected_if")
    @classmethod
    def validate_pin_expr(cls, v: str) -> str:
        if not _PIN_EXPR_RE.match(v.strip()):
            raise ValueError(f"Invalid ApiVersionPin comparator: {v!r}")
        return v.strip()


class BlastRadiusHints(Strict):
    cross_boundary: bool = False
    conditional: bool = False
    coupled_surfaces: list[Literal["frontend", "webhook", "db", "business_logic"]] = []
    escalate_if_repo_signals: list[str] = []
    note: str = ""


class CodemodRule(Strict):
    rule_id: str
    kind: RuleKind
    match_symbol: str
    new_symbol: str | None = None
    kwarg_map: dict[str, str] = {}
    drop_kwargs: list[str] = []
    preconditions: list[str] = []
    paired_test_rewrites: bool = False


class ContractSchemaDelta(Strict):
    openapi_operation_id: str | None = None
    http_method: str | None = None
    path: str | None = None
    removed_request_params: list[str] = []
    added_required_request_params: list[str] = []
    renamed_request_params: dict[str, str] = {}
    request_body_schema: dict[str, Any] | None = None
    oasdiff_report_sha256: str | None = None


class ChangeSpec(Strict):
    spec_id: str
    schema_version: Literal["1"] = "1"
    vendor: Vendor
    sdk_package: str
    title: str
    severity: Severity
    affected_sdk_range: str
    target_sdk_range: str
    pinned_api_versions: list[ApiVersionPin] = []
    deprecation_date: date | None = None
    sunset_date: date | None = None
    blast_radius_hints: BlastRadiusHints = BlastRadiusHints()
    deterministic_codemod_rule: list[CodemodRule] = []
    contract_schema_delta: ContractSchemaDelta | None = None
    nondeterministic_behavior: bool = False
    source_urls: list[str] = []
    bundle_sha256: str | None = None
    signature_b64: str | None = None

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


# ---------- Patch plan ----------
class AuthorizedSpan(Strict):
    file: str
    start_line: int
    end_line: int
    role: PatchRole
    source_reason: str


class StructuredEdit(Strict):
    file: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    old_text_sha256: str
    new_text: str
    reason: str
    role: PatchRole


class FilePatch(Strict):
    file: str
    kind: Literal["libcst_transform", "unified_diff_hunk", "structured_edit"]
    rule_id: str | None = None
    hunks: list[str] = []
    edits: list[StructuredEdit] = []
    role: PatchRole
    tier: Literal["A_deterministic", "B_llm"]


class PatchPlan(Strict):
    plan_id: str
    spec_id: str
    call_ids: list[str]
    authorized_spans: list[AuthorizedSpan] = []
    patches: list[FilePatch]
    skipped_call_ids: list[str] = []
    token_budget_in: int
    token_budget_out: int


# ---------- Verification ----------
class ToolResult(Strict):
    tool: str
    status: ToolStatus
    ok: bool
    new_errors: int = 0
    summary: str = ""
    log_path: str | None = None


# ---------- PROVISIONAL: not defined in ARCHITECTURE.md ----------
class MigrationResult(Strict):
    """Migration engine -> verification hand-off. Revisit when the engine exists."""

    base_repo: Path  # original tree at base_sha, only ever read
    patched_repo: Path  # .patchwright/wt/<spec-id> worktree
    spec: ChangeSpec
    plan: PatchPlan  # patches[].file are paths relative to the repo root
