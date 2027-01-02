"""Hybrid model-agnostic LLM gateway (Tier 1 local, Tier 2 free_cloud, Tier 3 frontier)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import urlparse

import httpx
import instructor
import litellm
import tiktoken
from pydantic import BaseModel

from patchwright.llm.ratelimit import (
    LLMBudgetTracker,
    TokenBucket,
    call_with_backoff,
)
from patchwright.llm.scrub import scrub_text

T = TypeVar("T", bound=BaseModel)
LLMTier = Literal["local", "free_cloud", "frontier"]

_THINK_BLOCK_RE = re.compile(
    r"<(?:think|reasoning)>[\s\S]*?</(?:think|reasoning)>",
    re.IGNORECASE,
)


class AirgapViolationError(RuntimeError):
    """Raised when --airgap is set and LLM_BASE_URL is non-loopback/non-allowlisted."""


class PromptTooLargeError(ValueError):
    """Raised when a prompt exceeds the configured input token cap (signals caller to prune)."""


class CapabilityProbeError(RuntimeError):
    """Raised when the configured LLM endpoint fails structured JSON capability probing."""


@dataclass(frozen=True)
class LLMConfig:
    """Configuration for LLMGateway loaded from env and optional patchwright.toml."""

    base_url: str = ""
    model: str = ""
    api_key: str = ""
    tier: LLMTier = "local"
    rpm: int = 5
    tpm: int = 0
    max_usd_per_run: float = 0.30
    max_calls_per_run: int = 30
    max_in_tokens: int = 24_000
    reasoning_effort: str | None = "off"
    engine: str | None = None
    airgap: bool = False
    allowlisted_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")

    @classmethod
    def from_env_and_toml(
        cls,
        *,
        toml_path: Path | None = None,
        airgap: bool = False,
    ) -> LLMConfig:
        toml_llm: dict[str, Any] = {}
        toml_local: dict[str, Any] = {}
        cfg_file = toml_path or Path("patchwright.toml")
        if cfg_file.is_file():
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            toml_llm = dict(data.get("llm", {}))
            toml_local = dict(toml_llm.get("local", {}))

        raw_tier = str(os.environ.get("LLM_TIER", toml_llm.get("tier") or "local")).strip().lower()
        tier: LLMTier = raw_tier if raw_tier in {"local", "free_cloud", "frontier"} else "local"  # type: ignore[assignment]

        base_url = os.environ.get(
            "LLM_BASE_URL",
            str(toml_local.get("base_url", toml_llm.get("base_url", ""))),
        ).strip()
        model = os.environ.get(
            "LLM_MODEL",
            str(toml_local.get("model_id", toml_llm.get("model", ""))),
        ).strip()
        api_key = os.environ.get("LLM_API_KEY", str(toml_llm.get("api_key", ""))).strip()
        default_rpm = 0 if tier == "local" else 5
        rpm = int(os.environ.get("LLM_RPM", toml_llm.get("rpm", default_rpm)) or default_rpm)
        tpm = int(os.environ.get("LLM_TPM", toml_llm.get("tpm", 0)) or 0)
        max_usd = float(
            os.environ.get("MAX_USD_PER_RUN", toml_llm.get("max_usd_per_run", 0.30)) or 0.30
        )
        reasoning_effort = os.environ.get(
            "LLM_REASONING_EFFORT",
            toml_llm.get("reasoning_effort", "off"),
        )
        engine = os.environ.get("LLM_ENGINE", toml_local.get("engine", toml_llm.get("engine")))
        return cls(
            base_url=base_url,
            model=model,
            api_key=api_key,
            tier=tier,
            rpm=rpm,
            tpm=tpm,
            max_usd_per_run=max_usd,
            reasoning_effort=reasoning_effort or None,
            engine=engine,
            airgap=airgap,
        )


def count_tokens(text: str, model: str | None = None) -> int:
    """Estimate token count using tiktoken with cl100k_base fallback."""
    try:
        enc = tiktoken.encoding_for_model(model) if model else tiktoken.get_encoding("cl100k_base")
    except KeyError:
        enc = tiktoken.get_encoding("cl100k_base")
    return len(enc.encode(text))


def strip_reasoning_channel(raw: str) -> str:
    """Strip <think>/<reasoning> blocks emitted by thinking checkpoints."""
    return _THINK_BLOCK_RE.sub("", raw).strip()


def validate_airgap_url(base_url: str, allowlisted_hosts: tuple[str, ...]) -> None:
    """Ensure base_url is loopback or explicitly allowlisted when --airgap is active."""
    if not base_url:
        raise AirgapViolationError("--airgap requires a local loopback LLM_BASE_URL")
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if host not in {h.lower() for h in allowlisted_hosts}:
        raise AirgapViolationError(
            f"--airgap blocks non-loopback LLM_BASE_URL host {host!r} ({base_url})"
        )


class LLMGateway:
    """Unified OpenAI-compatible gateway over LiteLLM + Instructor."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        audit_log_path: Path | None = None,
        keep_snippets: bool = False,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self.config = config or LLMConfig.from_env_and_toml()
        if self.config.airgap:
            validate_airgap_url(self.config.base_url, self.config.allowlisted_hosts)
        self.audit_log_path = audit_log_path
        self.keep_snippets = keep_snippets
        self.budget = budget or LLMBudgetTracker(
            max_calls=self.config.max_calls_per_run,
            max_in_per_call=self.config.max_in_tokens,
            max_usd_per_run=0.0 if self.config.tier in {"local", "free_cloud"} else self.config.max_usd_per_run,
        )
        # Token bucket is active on free_cloud and bypassed when tier == "local" or rpm <= 0.
        effective_rpm = 0 if self.config.tier == "local" else self.config.rpm
        self._bucket = TokenBucket(rpm=effective_rpm, burst=1)
        self._structured_mode: Literal["json_schema", "guided_json"] = "json_schema"

    def _timeout_seconds(self) -> float:
        return 60.0 if self.config.tier == "local" else 90.0

    def _litellm_model_name(self) -> str:
        model = self.config.model
        if self.config.base_url and not model.startswith("openai/"):
            return f"openai/{model}"
        return model

    def probe_capabilities(self) -> dict[str, Any]:
        """Probe OpenAI-compatible endpoint for model readiness & structured JSON support."""
        if self.config.airgap:
            validate_airgap_url(self.config.base_url, self.config.allowlisted_hosts)
        if not self.config.model:
            raise CapabilityProbeError("LLM_MODEL is not configured")

        if self.config.base_url:
            models_url = self.config.base_url.rstrip("/") + "/models"
            try:
                resp = httpx.get(
                    models_url,
                    headers={"Authorization": f"Bearer {self.config.api_key or 'dummy'}"},
                    timeout=10.0,
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise CapabilityProbeError(
                    f"Failed to probe local LLM server at {models_url}: {exc}"
                ) from exc

        return {
            "tier": self.config.tier,
            "model": self.config.model,
            "engine": self.config.engine,
            "structured_mode": self._structured_mode,
        }

    def _write_audit_entry(self, entry: dict[str, Any]) -> None:
        if self.audit_log_path is None:
            return
        self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[T],
        max_in_tokens: int = 24_000,
        max_out_tokens: int = 4_000,
        temperature: float = 0.0,
        seed: int | None = 0,
    ) -> T:
        """Run scrubbed, token-capped, rate-limited structured generation."""
        if self.config.airgap:
            validate_airgap_url(self.config.base_url, self.config.allowlisted_hosts)

        scrubbed_sys = scrub_text(system)
        scrubbed_user = scrub_text(user)

        effective_in_cap = min(max_in_tokens, self.config.max_in_tokens)
        est_in = count_tokens(scrubbed_sys.text + "\n" + scrubbed_user.text, self.config.model)
        if est_in > effective_in_cap:
            raise PromptTooLargeError(
                f"Prompt token count {est_in} exceeds cap {effective_in_cap}; re-prune context"
            )

        self.budget.check_before_call(est_in)
        self._bucket.acquire()

        client = instructor.from_litellm(litellm.completion, mode=instructor.Mode.JSON)
        kwargs: dict[str, Any] = {
            "model": self._litellm_model_name(),
            "messages": [
                {"role": "system", "content": scrubbed_sys.text},
                {"role": "user", "content": scrubbed_user.text},
            ],
            "response_model": schema,
            "max_retries": 1,
            "max_tokens": max_out_tokens,
            "temperature": temperature,
            "timeout": self._timeout_seconds(),
        }
        if seed is not None:
            kwargs["seed"] = seed
        if self.config.base_url:
            kwargs["api_base"] = self.config.base_url
        if self.config.api_key:
            kwargs["api_key"] = self.config.api_key
        if self.config.reasoning_effort:
            kwargs["reasoning_effort"] = self.config.reasoning_effort

        started = time.monotonic()

        def _invoke() -> T:
            return client.chat.completions.create(**kwargs)

        try:
            result = call_with_backoff(_invoke)
        except Exception as exc:
            # Fallback to guided_json extra_body for local endpoints that reject json_schema
            if self.config.tier == "local" and "json_schema" in str(exc).lower():
                self._structured_mode = "guided_json"
                kwargs["extra_body"] = {"guided_json": schema.model_json_schema()}
                result = call_with_backoff(_invoke)
            else:
                raise

        latency_ms = int((time.monotonic() - started) * 1000)
        est_out = count_tokens(result.model_dump_json(), self.config.model)
        self.budget.record(in_tokens=est_in, out_tokens=est_out, usd=0.0)

        prompt_hash = hashlib.sha256(
            (scrubbed_sys.text + "\n" + scrubbed_user.text).encode("utf-8")
        ).hexdigest()
        audit_entry: dict[str, Any] = {
            "tier": self.config.tier,
            "model": self.config.model,
            "engine": self.config.engine,
            "prompt_sha256": prompt_hash,
            "schema": schema.__name__,
            "tokens_in": est_in,
            "tokens_out": est_out,
            "redactions": len(scrubbed_sys.redactions) + len(scrubbed_user.redactions),
            "latency_ms": latency_ms,
        }
        if self.keep_snippets:
            audit_entry["system"] = scrubbed_sys.text
            audit_entry["user"] = scrubbed_user.text
        self._write_audit_entry(audit_entry)
        return result
