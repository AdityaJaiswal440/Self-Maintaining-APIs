"""Check the request body a call sends against the OpenAPI schema of the spec."""

from __future__ import annotations

import math
from typing import Any

import jsonschema

from patchwright.schemas import (
    ChangeSpec,
    ContractCheck,
)
from patchwright.verify.l3.common import make_check

_SDK_TRANSPORT_KWARGS = frozenset(
    {
        "api_key",
        "stripe_version",
        "stripe_account",
        "stripe_context",
        "max_network_retries",
        "idempotency_key",
        "content_type",
        "headers",
        "extra_headers",
        "extra_query",
        "extra_body",
        "timeout",
        "options",
    }
)
# As keyword arguments these are options. Inside the `params` dict of a StripeClient call they are
# sent to Stripe as data instead, and the SDK's own types do not catch that.
_NOT_IN_PARAMS = frozenset({"api_key", "idempotency_key", "stripe_account", "stripe_version"})


def _placeholder_for_schema(prop_schema: dict[str, Any] | None) -> Any:
    if not isinstance(prop_schema, dict):
        return "placeholder"
    if "const" in prop_schema:
        return prop_schema["const"]
    enum = prop_schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]

    ptype = prop_schema.get("type")
    if isinstance(ptype, list):
        non_null = [t for t in ptype if t != "null"]
        ptype = non_null[0] if non_null else "null"

    if ptype == "null":
        return None
    if ptype == "integer":
        return max(1, int(prop_schema.get("minimum", 1)))
    if ptype == "number":
        return max(1.0, float(prop_schema.get("minimum", 1.0)))
    if ptype == "boolean":
        return True
    if ptype == "array":
        item_schema = prop_schema.get("items")
        if isinstance(item_schema, dict):
            return [_placeholder_for_schema(item_schema)]
        return []
    if ptype == "object":
        obj: dict[str, Any] = {}
        props = prop_schema.get("properties")
        req = prop_schema.get("required") or []
        if isinstance(props, dict):
            for req_key in req:
                if req_key in props and isinstance(props[req_key], dict):
                    obj[req_key] = _placeholder_for_schema(props[req_key])
        return obj
    if ptype == "string":
        return "placeholder"

    for union_key in ("oneOf", "anyOf"):
        branches = prop_schema.get(union_key)
        if isinstance(branches, list) and branches:
            non_null_branches = [
                b for b in branches if isinstance(b, dict) and b.get("type") != "null"
            ]
            candidates_order = non_null_branches or [b for b in branches if isinstance(b, dict)]
            first_candidate: Any = None
            for idx, branch in enumerate(candidates_order):
                candidate = _placeholder_for_schema(branch)
                if idx == 0:
                    first_candidate = candidate
                try:
                    jsonschema.validate(instance=candidate, schema=prop_schema)
                    return candidate
                except jsonschema.ValidationError:
                    continue
            return first_candidate

    return "placeholder"


def _metadata_as_sent(metadata: Any, props: Any) -> Any:
    """Stripe sends metadata as text: a plain number in a text field arrives as a string.

    Everything else (lists, dicts, None, booleans) is left as it is, for the schema to judge.
    """
    schema = props.get("metadata") if isinstance(props, dict) else None
    if not isinstance(metadata, dict) or not isinstance(schema, dict):
        return metadata
    known, other = schema.get("properties") or {}, schema.get("additionalProperties")

    def as_sent(key: Any, value: Any) -> Any:
        field = known.get(key, other)
        is_text = isinstance(field, dict) and field.get("type") == "string"
        is_number = type(value) in (int, float) and math.isfinite(value)  # bool is not a number
        return str(value) if is_text and is_number else value

    return {key: as_sent(key, value) for key, value in metadata.items()}


def _validate_payload_against_schema(
    call_id: str,
    payload: dict[str, tuple[Any, bool]],
    spec: ChangeSpec,
    params_keys: list[str] | None = None,
) -> ContractCheck | None:
    if misplaced := sorted(_NOT_IN_PARAMS & {*(params_keys or [])}):
        detail = f"Request option(s) {misplaced} inside `params` are sent to Stripe as data"
        return make_check(call_id, detail, method="openapi_request")

    delta = spec.contract_schema_delta
    if delta is None:
        return None

    filtered = {k: v for k, v in payload.items() if k not in _SDK_TRANSPORT_KWARGS}
    for removed in delta.removed_request_params:
        if removed in filtered:
            return make_check(
                call_id,
                f"Removed request parameter {removed!r} still present in call payload",
                method="openapi_request",
            )

    for req_param in delta.added_required_request_params:
        if req_param not in filtered:
            return make_check(
                call_id,
                f"Added required request parameter {req_param!r} missing from call payload",
                method="openapi_request",
            )

    if delta.request_body_schema is None:
        return make_check(
            call_id, "Contract param delta checks passed", method="openapi_request", ok=True
        )

    schema = delta.request_body_schema
    props = schema.get("properties") if isinstance(schema, dict) else None
    concrete_payload: dict[str, Any] = {}
    for k, (val, is_lit) in filtered.items():
        if is_lit:
            is_metadata = k == "metadata" and spec.sdk_package == "stripe"
            concrete_payload[k] = _metadata_as_sent(val, props) if is_metadata else val
        else:
            prop_schema = props.get(k) if isinstance(props, dict) else None
            concrete_payload[k] = _placeholder_for_schema(prop_schema)

    try:
        jsonschema.validate(instance=concrete_payload, schema=schema)
        return make_check(
            call_id,
            f"Payload matches OpenAPI request schema ({len(concrete_payload)} field(s))",
            method="openapi_request",
            ok=True,
        )
    except jsonschema.ValidationError as exc:
        return make_check(
            call_id, f"OpenAPI request schema violation: {exc.message}", method="openapi_request"
        )


def _may_miss_required(probe: dict[str, Any], spec: ChangeSpec) -> bool:
    """A required key that is only set on some paths is missing on the others."""
    delta = spec.contract_schema_delta
    if delta is None:
        return False
    required = (delta.request_body_schema or {}).get("required", [])
    return bool({*required, *delta.added_required_request_params} & {*probe["maybe_keys"]})
