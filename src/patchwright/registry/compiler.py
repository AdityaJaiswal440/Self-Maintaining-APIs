"""Build-time ChangeSpec compiler: OpenAPI schema slicer, oasdiff integration, and signing."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import ValidationError

from patchwright.orchestrator import RegistryIntegrityError
from patchwright.registry.loader import (
    RegistryEntry,
    RegistryIndex,
    canonical_spec_bytes,
    compute_spec_sha256,
)
from patchwright.schemas import ChangeSpec, ContractSchemaDelta


def _resolve_json_pointer(doc: dict[str, Any], pointer: str) -> Any:
    """Resolve an internal JSON pointer like '#/components/schemas/Foo'."""
    if not pointer.startswith("#/"):
        raise RegistryIntegrityError(f"External or unsupported $ref pointer: {pointer!r}")
    cur: Any = doc
    for part in pointer[2:].split("/"):
        unescaped = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(cur, dict) or unescaped not in cur:
            raise RegistryIntegrityError(f"Unresolvable $ref pointer: {pointer!r}")
        cur = cur[unescaped]
    return cur


def _flatten_schema(
    node: Any,
    root_doc: dict[str, Any],
    *,
    visiting: frozenset[str] = frozenset(),
) -> Any:
    """Recursively inline internal $ref schemas with cycle protection."""
    if isinstance(node, list):
        return [_flatten_schema(item, root_doc, visiting=visiting) for item in node]
    if not isinstance(node, dict):
        return node

    if "$ref" in node:
        ref = node["$ref"]
        if not isinstance(ref, str):
            raise RegistryIntegrityError(f"Non-string $ref encountered: {ref!r}")
        if ref in visiting:
            # Break recursive schema cycles cleanly without infinite expansion.
            return {"type": "object", "description": f"recursive ref: {ref}"}
        target = _resolve_json_pointer(root_doc, ref)
        resolved = _flatten_schema(target, root_doc, visiting=visiting | {ref})
        siblings = {
            k: _flatten_schema(v, root_doc, visiting=visiting)
            for k, v in node.items()
            if k != "$ref"
        }
        if isinstance(resolved, dict) and siblings:
            merged = dict(resolved)
            merged.update(siblings)
            return merged
        return resolved

    return {
        k: _flatten_schema(v, root_doc, visiting=visiting)
        for k, v in node.items()
    }


def _merge_allof_schemas(node: Any) -> Any:
    """Recursively flatten object composition ``allOf`` blocks after ``$ref`` expansion."""
    if isinstance(node, list):
        return [_merge_allof_schemas(item) for item in node]
    if not isinstance(node, dict):
        return node

    merged_children = {k: _merge_allof_schemas(v) for k, v in node.items()}
    all_of = merged_children.get("allOf")
    if not isinstance(all_of, list) or not all_of:
        return _normalize_overlapping_oneof(merged_children)

    parts = [part for part in all_of if isinstance(part, dict)]
    if len(parts) != len(all_of) or not all(
        ("properties" in part or part.get("type") == "object" or "required" in part)
        for part in parts
    ):
        return _normalize_overlapping_oneof(merged_children)

    out: dict[str, Any] = {k: v for k, v in merged_children.items() if k != "allOf"}
    props: dict[str, Any] = dict(out.get("properties") or {})
    required: list[str] = list(out.get("required") or [])

    for part in parts:
        if "type" in part and "type" not in out:
            out["type"] = part["type"]
        if "description" in part and "description" not in out:
            out["description"] = part["description"]
        part_props = part.get("properties")
        if isinstance(part_props, dict):
            props.update(part_props)
        part_req = part.get("required")
        if isinstance(part_req, list):
            for field_name in part_req:
                if field_name not in required:
                    required.append(field_name)
        if "additionalProperties" in part and "additionalProperties" not in out:
            out["additionalProperties"] = part["additionalProperties"]

    if props:
        out["properties"] = props
    if required:
        out["required"] = required
    return _normalize_overlapping_oneof(out)


def _normalize_overlapping_oneof(node: dict[str, Any]) -> dict[str, Any]:
    """Convert redundant ``oneOf: [{type: T}, {type: T, enum: [...]}]`` hints into ``anyOf``.

    Some upstream OpenAPI specs (e.g. ``openai/openai-openapi@2.0.0``) write ``oneOf`` for
    extensible string enums, which strictly rejects any enum member under JSON Schema ``oneOf``.
    """
    one_of = node.get("oneOf")
    if isinstance(one_of, list) and len(one_of) >= 2:
        unconstrained_types = {
            branch.get("type")
            for branch in one_of
            if isinstance(branch, dict)
            and isinstance(branch.get("type"), str)
            and not (set(branch.keys()) - {"type", "description", "title", "example", "default"})
        }
        has_overlapping_enum = any(
            isinstance(branch, dict)
            and branch.get("type") in unconstrained_types
            and isinstance(branch.get("enum"), list)
            for branch in one_of
        )
        if has_overlapping_enum:
            return {("anyOf" if k == "oneOf" else k): v for k, v in node.items()}
    return node


def _server_base_paths(openapi_doc: dict[str, Any]) -> list[str]:
    """Extract normalized non-empty base path prefixes from OpenAPI ``servers`` entries."""
    servers = openapi_doc.get("servers")
    if not isinstance(servers, list):
        return []
    prefixes: list[str] = []
    for entry in servers:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            continue
        parsed_path = urlparse(url).path.rstrip("/")
        if parsed_path and parsed_path not in prefixes:
            prefixes.append(parsed_path)
    return prefixes


def extract_operation_schema(
    openapi_doc: dict[str, Any],
    *,
    operation_id: str | None = None,
    http_method: str | None = None,
    path: str | None = None,
) -> dict[str, Any] | None:
    """
    Extract and $ref-flatten the requestBody JSON Schema for a single OpenAPI operation.
    """
    paths = openapi_doc.get("paths", {})
    if not isinstance(paths, dict):
        return None

    server_prefixes = _server_base_paths(openapi_doc)
    target_op: dict[str, Any] | None = None
    for candidate_path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        if (
            path is not None
            and candidate_path != path
            and not any(f"{prefix}{candidate_path}" == path for prefix in server_prefixes)
        ):
            continue
        for method_key, op_obj in path_item.items():
            if not isinstance(op_obj, dict):
                continue
            if http_method is not None and method_key.lower() != http_method.lower():
                continue
            if operation_id is not None and op_obj.get("operationId") != operation_id:
                continue
            target_op = op_obj
            break
        if target_op is not None:
            break

    if target_op is None:
        return None

    request_body = target_op.get("requestBody")
    if not request_body:
        return None
    resolved_body = _flatten_schema(request_body, openapi_doc)
    content = resolved_body.get("content", {})
    for media_type in ("application/json", "application/x-www-form-urlencoded"):
        if media_type in content and isinstance(content[media_type], dict):
            schema = content[media_type].get("schema")
            if isinstance(schema, dict):
                return copy.deepcopy(_merge_allof_schemas(schema))
    return None


def _run_oasdiff_if_available(
    old_spec: Path, new_spec: Path
) -> tuple[str | None, dict[str, Any] | list[Any] | None]:
    """
    Invoke pinned oasdiff binary when present on PATH; return (report_sha256, parsed_report).
    """
    oasdiff_bin = os.environ.get("PATCHWRIGHT_OASDIFF_BIN") or shutil.which("oasdiff")
    if not oasdiff_bin:
        return None, None

    proc = subprocess.run(
        [oasdiff_bin, "breaking", str(old_spec), str(new_spec), "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    # oasdiff returns exit 0 (no breaking) or 1 (breaking found when -err-ignore not set)
    if proc.returncode not in (0, 1):
        raise RegistryIntegrityError(
            f"oasdiff failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    stdout = proc.stdout.strip() or "{}"
    report_sha = hashlib.sha256(stdout.encode("utf-8")).hexdigest()
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        parsed = None
    return report_sha, parsed if isinstance(parsed, (dict, list)) else None


def _load_openapi_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise RegistryIntegrityError(f"OpenAPI spec file not found: {path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RegistryIntegrityError(f"Invalid JSON OpenAPI spec {path}: {exc}") from exc
    else:
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        loaded = yaml.load(text, Loader=loader)
    if not isinstance(loaded, dict):
        raise RegistryIntegrityError(f"OpenAPI spec must be a mapping: {path}")
    return loaded


def _sign_digest(sha256_hex: str, private_key_pem: bytes) -> str:
    key = load_pem_private_key(private_key_pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise RegistryIntegrityError("Signing key must be an Ed25519 private key")
    sig = key.sign(bytes.fromhex(sha256_hex))
    return base64.b64encode(sig).decode("ascii")


def compile_rule_file(
    rule_yaml_path: Path,
    *,
    private_key_pem: bytes | None = None,
) -> ChangeSpec:
    """Compile one human-authored rule YAML into a verified ChangeSpec."""
    raw = yaml.safe_load(rule_yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise RegistryIntegrityError(f"Rule YAML must be a mapping: {rule_yaml_path}")

    rest_cfg = raw.pop("openapi", None)
    contract_data: dict[str, Any] = dict(raw.get("contract_schema_delta") or {})

    if isinstance(rest_cfg, dict):
        old_rel = rest_cfg.get("old_spec")
        new_rel = rest_cfg.get("new_spec")
        if new_rel:
            new_path = (rule_yaml_path.parent / new_rel).resolve()
            new_doc = _load_openapi_file(new_path)
            op_schema = extract_operation_schema(
                new_doc,
                operation_id=contract_data.get("openapi_operation_id"),
                http_method=contract_data.get("http_method"),
                path=contract_data.get("path"),
            )
            if op_schema is None:
                raise RegistryIntegrityError(
                    f"Operation not found in OpenAPI spec {new_path} for {rule_yaml_path.name}"
                )
            contract_data["request_body_schema"] = op_schema

            if old_rel:
                old_path = (rule_yaml_path.parent / old_rel).resolve()
                old_doc = _load_openapi_file(old_path)
                report_sha, _ = _run_oasdiff_if_available(old_path, new_path)
                if report_sha is None:
                    # Deterministic fallback digest over old vs new operation schemas
                    old_schema = extract_operation_schema(
                        old_doc,
                        operation_id=contract_data.get("openapi_operation_id"),
                        http_method=contract_data.get("http_method"),
                        path=contract_data.get("path"),
                    )
                    delta_bytes = json.dumps(
                        {"old": old_schema, "new": op_schema},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    report_sha = hashlib.sha256(delta_bytes).hexdigest()
                contract_data["oasdiff_report_sha256"] = report_sha

    if contract_data:
        try:
            raw["contract_schema_delta"] = ContractSchemaDelta.model_validate(
                contract_data
            ).model_dump(mode="json")
        except ValidationError as exc:
            raise RegistryIntegrityError(f"Invalid contract_schema_delta in {rule_yaml_path}: {exc}") from exc

    raw["bundle_sha256"] = None
    raw["signature_b64"] = None
    try:
        validated = ChangeSpec.model_validate(raw)
    except ValidationError as exc:
        raise RegistryIntegrityError(
            f"ChangeSpec validation failed for {rule_yaml_path}: {exc}"
        ) from exc

    sha256_hex = compute_spec_sha256(validated.model_dump(mode="json"))
    sig_b64 = _sign_digest(sha256_hex, private_key_pem) if private_key_pem else None
    return validated.model_copy(update={"bundle_sha256": sha256_hex, "signature_b64": sig_b64})


def build_registry(
    rules_dir: Path = Path("rules"),
    out_dir: Path = Path("registry"),
    *,
    private_key_pem: bytes | None = None,
) -> RegistryIndex:
    """
    Compile all human-reviewed rule YAMLs (explicitly ignoring rules/_drafts/)
    into canonical JSON ChangeSpecs and registry/index.json.
    """
    if not rules_dir.is_dir():
        raise RegistryIntegrityError(f"Rules directory not found: {rules_dir}")

    yaml_files = sorted(
        p
        for p in rules_dir.rglob("*.yaml")
        if not any(part.startswith("_") for part in p.relative_to(rules_dir).parts)
    )
    if not yaml_files:
        raise RegistryIntegrityError(f"No curated rule YAML files found under {rules_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    entries: dict[str, RegistryEntry] = {}

    for rule_path in yaml_files:
        spec = compile_rule_file(rule_path, private_key_pem=private_key_pem)
        if spec.spec_id in entries:
            raise RegistryIntegrityError(f"Duplicate spec_id encountered: {spec.spec_id!r}")

        vendor_dir = out_dir / spec.vendor.value
        vendor_dir.mkdir(parents=True, exist_ok=True)
        out_file = vendor_dir / f"{spec.spec_id}.json"

        raw_json = spec.model_dump(mode="json")
        # Persist canonical JSON with embedded bundle_sha256 & signature_b64
        out_file.write_text(
            json.dumps(raw_json, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        assert spec.bundle_sha256 is not None
        entries[spec.spec_id] = RegistryEntry(
            path=f"{spec.vendor.value}/{spec.spec_id}.json",
            sha256=spec.bundle_sha256,
            signature_b64=spec.signature_b64,
        )

    index = RegistryIndex(entries=entries)
    index_path = out_dir / "index.json"
    index_path.write_text(
        json.dumps(index.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return index


def draft_rule(
    *,
    spec_id: str,
    vendor: str = "openai",
    title: str = "TODO: describe breaking API change",
    rules_dir: Path = Path("rules"),
) -> Path:
    """Write a draft rule template into rules/_drafts/ (never compiled automatically)."""
    drafts_dir = rules_dir / "_drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    target = drafts_dir / f"{spec_id}.yaml"
    template = {
        "spec_id": spec_id,
        "schema_version": "1",
        "vendor": vendor,
        "sdk_package": vendor,
        "title": title,
        "severity": "mandatory_breaking",
        "affected_sdk_range": "<1.0.0",
        "target_sdk_range": ">=1.0.0",
        "pinned_api_versions": [],
        "blast_radius_hints": {
            "cross_boundary": False,
            "conditional": False,
            "coupled_surfaces": [],
            "escalate_if_repo_signals": [],
            "note": "DRAFT - human review required before moving to rules/<vendor>/",
        },
        "deterministic_codemod_rule": [
            {
                "rule_id": f"{vendor[:2]}-draft-001",
                "kind": "rename_kwarg",
                "match_symbol": f"{vendor}.Example.call",
                "kwarg_map": {"old_arg": "new_arg"},
                "paired_test_rewrites": False,
            }
        ],
    }
    header = "# DRAFT: human review required; move to rules/<vendor>/ before building\n"
    target.write_text(header + yaml.safe_dump(template, sort_keys=False), encoding="utf-8")
    return target


__all__ = [
    "build_registry",
    "canonical_spec_bytes",
    "compile_rule_file",
    "draft_rule",
    "extract_operation_schema",
]
