"""Language-agnostic discovery protocol and report models."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from pydantic import Field

from patchwright.schemas import AuthorizedSpan, CallSiteEvidence, ChangeSpec, Strict


class GlobalConfigSite(Strict):
    """Module-level SDK configuration mutation (e.g., openai.api_key = ...)."""

    file: str
    line: int
    sdk: str
    attr: str
    symbol: str


class WrapperDefinition(Strict):
    """Package-local wrapper function/method enclosing or forwarding to an API call."""

    qualname: str
    file: str
    start_line: int
    end_line: int
    forwards_kwargs: bool = False


class DiscoveryReport(Strict):
    """Complete output of Phase 2 context-aware repository discovery."""

    call_sites: list[CallSiteEvidence] = Field(default_factory=list)
    unparseable_files: list[dict[str, str]] = Field(default_factory=list)
    global_sdk_configs: list[GlobalConfigSite] = Field(default_factory=list)
    wrapper_definitions: dict[str, WrapperDefinition] = Field(default_factory=dict)
    dynamic_origin_spans: dict[str, list[AuthorizedSpan]] = Field(default_factory=dict)
    ambiguous_files: list[str] = Field(default_factory=list)


class LanguageAdapter(Protocol):
    """Pluggable codebase discovery adapter (Python in v1; TypeScript in v2)."""

    def discover(self, repo_root: Path, specs: list[ChangeSpec]) -> DiscoveryReport:
        """Scan repo_root for call sites affected by any spec in specs."""
        ...
