"""Pre-LLM secret scrubber and sensitive file deny-list (Section 6.6)."""

from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_DENIED_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)\.env(\.|$)", re.IGNORECASE),
    re.compile(r"\.pem$", re.IGNORECASE),
    re.compile(r"\.key$", re.IGNORECASE),
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"credential", re.IGNORECASE),
)

# Ordered high-specificity patterns before generic assignment/entropy passes.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("stripe_webhook", re.compile(r"\bwhsec_[A-Za-z0-9]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
)

_ENV_ASSIGN_RE = re.compile(
    r"""(?P<prefix>\b[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY|ACCESS_KEY|AUTH_KEY)[A-Z0-9_]*\s*[:=]\s*["']?)(?P<val>[^\s"'#]{8,})(?P<suffix>["']?)"""
)

# Candidate high-entropy tokens (base64 / hex / urlsafe tokens of length >= 20).
_ENTROPY_TOKEN_RE = re.compile(r"\b[A-Za-z0-9+/=_-]{20,}\b")


@dataclass(frozen=True)
class ScrubResult:
    """Result of scrubbing a prompt string."""

    text: str
    redactions: list[dict[str, str]] = field(default_factory=list)


def is_denied_path(path: str | Path) -> bool:
    """Return True if slices from `path` must never be sent to an LLM."""
    posix = Path(path).as_posix()
    return any(pat.search(posix) for pat in _DENIED_FILE_PATTERNS)


def shannon_entropy(value: str) -> float:
    """Compute Shannon entropy in bits per character."""
    if not value:
        return 0.0
    length = len(value)
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _redaction_tag(kind: str, secret: str) -> str:
    digest = hashlib.sha256(secret.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"<REDACTED:{kind}:{digest}>"


def _looks_like_high_entropy_secret(token: str) -> bool:
    """Avoid redacting ordinary snake_case identifiers while catching random secrets."""
    if token.startswith("<REDACTED:"):
        return False
    if len(token) < 20:
        return False
    # Require mixed character evidence (digit or +/= or mixed case without long underscore words)
    has_digit = any(c.isdigit() for c in token)
    has_b64_sym = any(c in "+/=" for c in token)
    has_upper = any(c.isupper() for c in token)
    has_lower = any(c.islower() for c in token)
    if not (has_digit or has_b64_sym or (has_upper and has_lower)):
        return False
    return shannon_entropy(token) >= 4.0


def scrub_text(text: str, *, extra_secrets: tuple[str, ...] = ()) -> ScrubResult:
    """Scrub credentials, private keys, sensitive assignments, and high-entropy secrets."""
    redactions: list[dict[str, str]] = []
    out = text

    def _record(kind: str, secret: str) -> str:
        tag = _redaction_tag(kind, secret)
        redactions.append({"kind": kind, "tag": tag})
        return tag

    # 1. Exact env/canary literals if present
    env_candidates = list(extra_secrets)
    for key in (
        "OPENAI_API_KEY",
        "STRIPE_API_KEY",
        "GITHUB_TOKEN",
        "LLM_API_KEY",
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        val = os.environ.get(key)
        if val and len(val) >= 8 and val != "dummy":
            env_candidates.append(val)

    for lit in env_candidates:
        if lit and lit in out:
            out = out.replace(lit, _record("env_literal", lit))

    # 2. Known credential regexes
    for kind, pattern in _SECRET_PATTERNS:
        out = pattern.sub(lambda m, k=kind: _record(k, m.group(0)), out)

    # 3. KEY=value / KEY: value assignments
    def _env_repl(m: re.Match[str]) -> str:
        val = m.group("val")
        if val.startswith("<REDACTED:"):
            return m.group(0)
        return f"{m.group('prefix')}{_record('env_assign', val)}{m.group('suffix')}"

    out = _ENV_ASSIGN_RE.sub(_env_repl, out)

    # 4. High-entropy base64/hex tokens
    def _entropy_repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if _looks_like_high_entropy_secret(tok):
            return _record("high_entropy", tok)
        return tok

    out = _ENTROPY_TOKEN_RE.sub(_entropy_repl, out)

    return ScrubResult(text=out, redactions=redactions)
