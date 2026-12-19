"""ChangeSpec bundle loader with SHA-256, optional Ed25519 signature, and URL validation."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from patchwright.orchestrator import RegistryIntegrityError
from patchwright.schemas import ChangeSpec

DEFAULT_ALLOWED_REGISTRY_HOSTS = frozenset({
    "raw.githubusercontent.com",
    "github.com",
})


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RegistryEntry(_StrictModel):
    """Single ChangeSpec entry in registry/index.json."""

    path: str
    sha256: str
    signature_b64: str | None = None


class RegistryIndex(_StrictModel):
    """Top-level registry/index.json manifest."""

    schema_version: Literal["1"] = "1"
    entries: dict[str, RegistryEntry] = Field(default_factory=dict)


def canonical_spec_bytes(raw_spec: dict[str, Any]) -> bytes:
    """
    Produce deterministic canonical UTF-8 JSON bytes for hashing.

    Clears bundle_sha256 and signature_b64 before canonicalization so the digest
    is invariant whether embedded in the bundle or stored only in index.json.
    """
    payload = dict(raw_spec)
    payload["bundle_sha256"] = None
    payload["signature_b64"] = None
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def compute_spec_sha256(raw_spec: dict[str, Any]) -> str:
    """Return lowercase hex SHA-256 of the canonicalized ChangeSpec payload."""
    return hashlib.sha256(canonical_spec_bytes(raw_spec)).hexdigest()


def verify_ed25519_signature(
    *,
    sha256_hex: str,
    signature_b64: str,
    public_key_pem: bytes,
) -> None:
    """Verify Ed25519 signature over raw 32-byte SHA-256 digest."""
    try:
        key = load_pem_public_key(public_key_pem)
        if not isinstance(key, Ed25519PublicKey):
            raise RegistryIntegrityError("Registry public key is not an Ed25519 key")
        sig = base64.b64decode(signature_b64, validate=True)
        key.verify(sig, bytes.fromhex(sha256_hex))
    except RegistryIntegrityError:
        raise
    except (ValueError, InvalidSignature) as exc:
        raise RegistryIntegrityError(f"Invalid ChangeSpec Ed25519 signature: {exc}") from exc


def _is_url(location: str) -> bool:
    parsed = urlparse(location)
    return parsed.scheme in {"http", "https"}


def _read_text_from_location(
    location: str,
    *,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_REGISTRY_HOSTS,
) -> str:
    if _is_url(location):
        parsed = urlparse(location)
        if parsed.scheme != "https":
            raise RegistryIntegrityError(f"Only HTTPS registry URLs are permitted: {location}")
        host = (parsed.hostname or "").lower()
        if host not in allowed_hosts:
            raise RegistryIntegrityError(
                f"Registry host {host!r} is not in allowed_hosts={sorted(allowed_hosts)}"
            )
        try:
            resp = httpx.get(location, timeout=15.0, follow_redirects=False)
            resp.raise_for_status()
            return resp.text
        except httpx.HTTPError as exc:
            raise RegistryIntegrityError(
                f"Failed to fetch registry resource {location}: {exc}"
            ) from exc

    path = Path(location)
    if not path.is_file():
        raise RegistryIntegrityError(f"Registry file does not exist: {path}")
    return path.read_text(encoding="utf-8")


def _resolve_entry_location(index_location: str, entry_path: str) -> str:
    if _is_url(entry_path):
        return entry_path
    if _is_url(index_location):
        base = index_location.rsplit("/", 1)[0]
        return f"{base}/{entry_path.lstrip('/')}"
    index_dir = Path(index_location).resolve().parent
    candidate = (index_dir / entry_path).resolve()
    try:
        candidate.relative_to(index_dir)
    except ValueError as exc:
        raise RegistryIntegrityError(
            f"Entry path escapes registry directory: {entry_path!r}"
        ) from exc
    return str(candidate)


def load_registry_index(
    index_location: str | Path,
    *,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_REGISTRY_HOSTS,
) -> RegistryIndex:
    """Load and schema-validate registry/index.json."""
    raw_text = _read_text_from_location(str(index_location), allowed_hosts=allowed_hosts)
    try:
        return RegistryIndex.model_validate_json(raw_text)
    except ValidationError as exc:
        raise RegistryIntegrityError(f"Invalid registry index schema: {exc}") from exc


def load_change_spec(
    *,
    spec_location: str | Path,
    expected_sha256: str,
    expected_signature_b64: str | None = None,
    public_key_pem: bytes | None = None,
    strict: bool = False,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_REGISTRY_HOSTS,
) -> ChangeSpec:
    """Load, verify SHA-256 + optional Ed25519 signature, and validate a ChangeSpec."""
    raw_text = _read_text_from_location(str(spec_location), allowed_hosts=allowed_hosts)
    try:
        raw_dict = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RegistryIntegrityError(f"Malformed ChangeSpec JSON at {spec_location}: {exc}") from exc

    if not isinstance(raw_dict, dict):
        raise RegistryIntegrityError(f"ChangeSpec JSON must be an object at {spec_location}")

    computed_sha = compute_spec_sha256(raw_dict)
    if computed_sha != expected_sha256:
        raise RegistryIntegrityError(
            f"ChangeSpec SHA-256 mismatch at {spec_location}: "
            f"expected {expected_sha256}, got {computed_sha}"
        )

    embedded_sha = raw_dict.get("bundle_sha256")
    if embedded_sha is not None and embedded_sha != computed_sha:
        raise RegistryIntegrityError(
            f"ChangeSpec embedded bundle_sha256 mismatch: {embedded_sha} != {computed_sha}"
        )

    sig = expected_signature_b64 or raw_dict.get("signature_b64")
    if strict and (sig is None or public_key_pem is None):
        raise RegistryIntegrityError(
            f"--strict mode requires a valid Ed25519 signature and public key for {spec_location}"
        )
    if sig is not None and public_key_pem is not None:
        verify_ed25519_signature(
            sha256_hex=computed_sha,
            signature_b64=sig,
            public_key_pem=public_key_pem,
        )

    try:
        return ChangeSpec.model_validate(raw_dict)
    except ValidationError as exc:
        raise RegistryIntegrityError(f"ChangeSpec schema validation failed: {exc}") from exc


def load_specs_from_registry(
    index_location: str | Path = Path("registry/index.json"),
    *,
    spec_ids: list[str] | None = None,
    public_key_pem: bytes | None = None,
    strict: bool = False,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_REGISTRY_HOSTS,
) -> list[ChangeSpec]:
    """Load and verify requested (or all) ChangeSpecs listed in a registry index."""
    index_str = str(index_location)
    index = load_registry_index(index_str, allowed_hosts=allowed_hosts)

    target_ids = spec_ids if spec_ids else list(index.entries.keys())
    specs: list[ChangeSpec] = []
    for sid in target_ids:
        if sid not in index.entries:
            raise RegistryIntegrityError(f"Requested spec_id {sid!r} not found in registry index")
        entry = index.entries[sid]
        entry_loc = _resolve_entry_location(index_str, entry.path)
        spec = load_change_spec(
            spec_location=entry_loc,
            expected_sha256=entry.sha256,
            expected_signature_b64=entry.signature_b64,
            public_key_pem=public_key_pem,
            strict=strict,
            allowed_hosts=allowed_hosts,
        )
        if spec.spec_id != sid:
            raise RegistryIntegrityError(
                f"Index key {sid!r} does not match bundle spec_id {spec.spec_id!r}"
            )
        specs.append(spec)
    return specs
