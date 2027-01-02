"""Unit tests for ChangeSpec registry compilation, SHA-256/Ed25519 verification, and schema slicing."""

import json
import subprocess
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from patchwright.orchestrator import EXIT_REGISTRY_ERROR, RegistryIntegrityError
from patchwright.registry import (
    build_registry,
    draft_rule,
    extract_operation_schema,
    load_specs_from_registry,
)
from patchwright.schemas import Severity


def _generate_ed25519_pair() -> tuple[bytes, bytes]:
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv_pem, pub_pem


def test_committed_openai_registry_loads_and_has_flattened_schema() -> None:
    specs = load_specs_from_registry(Path("registry/index.json"))
    by_id = {s.spec_id: s for s in specs}
    assert set(by_id) == {
        "openai-v1-chat-completions",
        "openai-max-completion-tokens",
        "openai-model-retire-gpt-4-0613",
        "openai-structured-outputs-feature",
        "stripe-charges-to-paymentintents",
        "stripe-invoice-billing-rename",
        "stripe-paymentintent-source-rename",
        "stripe-client-migration",
        "stripe-api-version-pin",
    }

    v1_spec = by_id["openai-v1-chat-completions"]
    assert v1_spec.severity == Severity.MANDATORY_BREAKING
    assert v1_spec.contract_schema_delta is not None
    body_schema = v1_spec.contract_schema_delta.request_body_schema
    assert body_schema is not None
    # Verify $ref into ChatMessage was flattened cleanly with no dangling $ref
    assert "$ref" not in json.dumps(body_schema)
    assert body_schema["properties"]["messages"]["items"]["properties"]["role"]["enum"]

    opt_spec = by_id["openai-structured-outputs-feature"]
    assert opt_spec.severity == Severity.OPTIONAL_FEATURE

    charges_spec = by_id["stripe-charges-to-paymentintents"]
    assert charges_spec.blast_radius_hints.cross_boundary is True
    assert "NEVER_AUTOAPPLY" in charges_spec.deterministic_codemod_rule[0].preconditions

    inv_spec = by_id["stripe-invoice-billing-rename"]
    assert inv_spec.contract_schema_delta is not None
    assert inv_spec.contract_schema_delta.request_body_schema is not None
    assert "$ref" not in json.dumps(inv_spec.contract_schema_delta.request_body_schema)
    assert "collection_method" in inv_spec.contract_schema_delta.request_body_schema["properties"]


def test_tampered_bundle_rejected_with_exit_code_3(tmp_path: Path) -> None:
    reg_dir = tmp_path / "registry"
    rules_dir = tmp_path / "rules"
    (rules_dir / "openai").mkdir(parents=True)
    (rules_dir / "openai" / "test-spec.yaml").write_text(
        """
spec_id: test-spec
schema_version: "1"
vendor: openai
sdk_package: openai
title: Test Spec
severity: mandatory_breaking
affected_sdk_range: "<1.0.0"
target_sdk_range: ">=1.0.0"
deterministic_codemod_rule:
  - rule_id: t-001
    kind: rename_kwarg
    match_symbol: openai.ChatCompletion.create
    kwarg_map: {engine: model}
""",
        encoding="utf-8",
    )
    build_registry(rules_dir=rules_dir, out_dir=reg_dir)

    bundle = reg_dir / "openai" / "test-spec.json"
    tampered = json.loads(bundle.read_text(encoding="utf-8"))
    tampered["title"] = "Tampered title!"
    bundle.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(RegistryIntegrityError) as exc_info:
        load_specs_from_registry(reg_dir / "index.json")
    assert exc_info.value.exit_code == EXIT_REGISTRY_ERROR


def test_ed25519_signing_and_strict_mode(tmp_path: Path) -> None:
    priv_pem, pub_pem = _generate_ed25519_pair()
    _, wrong_pub_pem = _generate_ed25519_pair()

    rules_dir = tmp_path / "rules"
    (rules_dir / "openai").mkdir(parents=True)
    (rules_dir / "openai" / "signed-spec.yaml").write_text(
        """
spec_id: signed-spec
schema_version: "1"
vendor: openai
sdk_package: openai
title: Signed Spec
severity: optional_feature
affected_sdk_range: ">=1.0.0"
target_sdk_range: ">=1.0.0"
""",
        encoding="utf-8",
    )
    reg_dir = tmp_path / "registry"
    build_registry(rules_dir=rules_dir, out_dir=reg_dir, private_key_pem=priv_pem)

    # Valid key + strict passes
    specs = load_specs_from_registry(reg_dir / "index.json", public_key_pem=pub_pem, strict=True)
    assert len(specs) == 1

    # Wrong key fails
    with pytest.raises(RegistryIntegrityError, match="Ed25519"):
        load_specs_from_registry(reg_dir / "index.json", public_key_pem=wrong_pub_pem, strict=True)

    # Strict mode without key fails even if signed
    with pytest.raises(RegistryIntegrityError, match="--strict"):
        load_specs_from_registry(reg_dir / "index.json", public_key_pem=None, strict=True)


def test_drafts_dir_excluded_from_registry_build(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    (rules_dir / "openai").mkdir(parents=True)
    draft_path = draft_rule(spec_id="draft-only-spec", rules_dir=rules_dir)
    assert draft_path.parent.name == "_drafts"

    (rules_dir / "openai" / "real-spec.yaml").write_text(
        """
spec_id: real-spec
schema_version: "1"
vendor: openai
sdk_package: openai
title: Real Spec
severity: optional_feature
affected_sdk_range: ">=1.0.0"
target_sdk_range: ">=1.0.0"
""",
        encoding="utf-8",
    )
    index = build_registry(rules_dir=rules_dir, out_dir=tmp_path / "registry")
    assert list(index.entries.keys()) == ["real-spec"]


def test_untrusted_registry_url_rejected() -> None:
    with pytest.raises(RegistryIntegrityError, match="Only HTTPS"):
        load_specs_from_registry("http://raw.githubusercontent.com/org/repo/main/index.json")

    with pytest.raises(RegistryIntegrityError, match="not in allowed_hosts"):
        load_specs_from_registry("https://evil.example.com/index.json")


def test_recursive_schema_ref_does_not_infinite_loop() -> None:
    doc = {
        "paths": {
            "/v1/test": {
                "post": {
                    "operationId": "testOp",
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Node"}}
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "Node": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Node"},
                    },
                }
            }
        },
    }
    schema = extract_operation_schema(doc, operation_id="testOp")
    assert schema is not None
    assert "recursive ref" in schema["properties"]["child"]["description"]


def test_oasdiff_binary_invocation_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules_dir = tmp_path / "rules"
    specs_dir = rules_dir / "_specs"
    vendor_dir = rules_dir / "stripe"
    specs_dir.mkdir(parents=True)
    vendor_dir.mkdir(parents=True)

    spec_yaml = """
openapi: "3.0.3"
paths:
  /v1/charges:
    post:
      operationId: postCharges
      requestBody:
        content:
          application/x-www-form-urlencoded:
            schema:
              type: object
              properties:
                amount: {type: integer}
"""
    (specs_dir / "old.yaml").write_text(spec_yaml, encoding="utf-8")
    (specs_dir / "new.yaml").write_text(spec_yaml, encoding="utf-8")
    (vendor_dir / "s.yaml").write_text(
        """
spec_id: stripe-test
schema_version: "1"
vendor: stripe
sdk_package: stripe
title: Stripe test
severity: optional_feature
affected_sdk_range: ">=2.0.0"
target_sdk_range: ">=2.0.0"
openapi:
  old_spec: ../_specs/old.yaml
  new_spec: ../_specs/new.yaml
contract_schema_delta:
  openapi_operation_id: postCharges
  http_method: POST
  path: /v1/charges
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/local/bin/oasdiff" if name == "oasdiff" else None
    )

    def _fake_run(cmd, **_kwargs):
        assert cmd[0] == "/usr/local/bin/oasdiff"
        return subprocess.CompletedProcess(cmd, 0, stdout='{"breaking": []}', stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    build_registry(rules_dir=rules_dir, out_dir=tmp_path / "registry")
    specs = load_specs_from_registry(tmp_path / "registry" / "index.json")
    assert specs[0].contract_schema_delta is not None
    assert specs[0].contract_schema_delta.oasdiff_report_sha256 is not None


def test_oasdiff_json_list_and_json_spec_and_allof_server_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules_dir = tmp_path / "rules"
    specs_dir = rules_dir / "_specs"
    vendor_dir = rules_dir / "openai"
    specs_dir.mkdir(parents=True)
    vendor_dir.mkdir(parents=True)

    spec_json = {
        "openapi": "3.1.0",
        "servers": [{"url": "https://api.example.com/v1"}],
        "paths": {
            "/chat/completions": {
                "post": {
                    "operationId": "createChatCompletion",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ChatReq"}
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "BaseReq": {
                    "type": "object",
                    "required": ["model"],
                    "properties": {"model": {"type": "string"}},
                },
                "ChatReq": {
                    "allOf": [
                        {"$ref": "#/components/schemas/BaseReq"},
                        {
                            "type": "object",
                            "required": ["messages"],
                            "properties": {
                                "messages": {"type": "array"},
                                "max_completion_tokens": {"type": "integer"},
                            },
                        },
                    ]
                },
            }
        },
    }
    (specs_dir / "old.json").write_text(json.dumps(spec_json), encoding="utf-8")
    (specs_dir / "new.json").write_text(json.dumps(spec_json), encoding="utf-8")
    (vendor_dir / "o.yaml").write_text(
        """
spec_id: openai-allof-test
schema_version: "1"
vendor: openai
sdk_package: openai
title: OpenAI allOf test
severity: optional_feature
affected_sdk_range: ">=1.0.0"
target_sdk_range: ">=1.0.0"
openapi:
  old_spec: ../_specs/old.json
  new_spec: ../_specs/new.json
contract_schema_delta:
  openapi_operation_id: createChatCompletion
  http_method: POST
  path: /v1/chat/completions
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/local/bin/oasdiff" if name == "oasdiff" else None
    )

    def _fake_list_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout='[{"id": "request-property-added", "level": 1}]',
            stderr="",
        )

    monkeypatch.setattr("subprocess.run", _fake_list_run)
    build_registry(rules_dir=rules_dir, out_dir=tmp_path / "registry")
    specs = load_specs_from_registry(tmp_path / "registry" / "index.json")
    delta = specs[0].contract_schema_delta
    assert delta is not None
    assert delta.oasdiff_report_sha256 is not None
    body = delta.request_body_schema
    assert body is not None
    assert "$ref" not in json.dumps(body)
    assert "allOf" not in body
    assert sorted(body["required"]) == ["messages", "model"]
    assert "max_completion_tokens" in body["properties"]


def test_real_upstream_compiled_bundles_in_repo_registry() -> None:
    specs = {
        s.spec_id: s for s in load_specs_from_registry(Path("registry/index.json"))
    }
    for sid, min_props, must_have in (
        ("openai-v1-chat-completions", 12, {"model", "messages", "max_tokens"}),
        ("openai-max-completion-tokens", 30, {"model", "messages", "max_completion_tokens"}),
        ("stripe-invoice-billing-rename", 30, {"customer", "collection_method", "auto_advance"}),
        ("stripe-paymentintent-source-rename", 30, {"amount", "currency", "payment_method"}),
    ):
        delta = specs[sid].contract_schema_delta
        assert delta is not None, sid
        assert delta.oasdiff_report_sha256 is not None, sid
        body = delta.request_body_schema
        assert body is not None, sid
        assert "$ref" not in json.dumps(body), sid
        props = body.get("properties", {})
        assert len(props) >= min_props, (sid, len(props))
        assert must_have.issubset(props.keys()), (sid, must_have - set(props.keys()))

    model_schema = specs["openai-v1-chat-completions"].contract_schema_delta.request_body_schema[
        "properties"
    ]["model"]
    assert "anyOf" in model_schema
    assert "oneOf" not in model_schema


def test_placeholder_handles_openapi_31_unions_const_and_nullable_types() -> None:
    import jsonschema

    from patchwright.verify.l3.payload import _placeholder_for_schema

    nullable_int = {"type": ["integer", "null"], "minimum": 5}
    assert _placeholder_for_schema(nullable_int) == 5

    union_messages = {
        "type": "array",
        "items": {
            "oneOf": [
                {
                    "type": "object",
                    "required": ["role", "content"],
                    "properties": {
                        "role": {"const": "developer", "type": "string"},
                        "content": {"anyOf": [{"type": "string"}, {"type": "array"}]},
                    },
                },
                {
                    "type": "object",
                    "required": ["role", "content"],
                    "properties": {
                        "role": {"enum": ["user"], "type": "string"},
                        "content": {"type": "string"},
                    },
                },
            ]
        },
    }
    generated = _placeholder_for_schema(union_messages)
    jsonschema.validate(generated, union_messages)
    assert generated == [{"role": "developer", "content": "placeholder"}]
