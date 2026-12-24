"""Decode recorded form data (`amount=500&metadata[order]=1`) with the help of its JSON schema.

A form has no types: every value is text. A value is converted only when the schema asks for that
type and the text is exactly how the type is written. Everything else is left as it is, so schema
validation still rejects it.
"""

from __future__ import annotations

import math
import re
from typing import Any

import jsonschema

_KEY = re.compile(r"([^\[\]]+)((?:\[[^\[\]]*\])*)")
_INTEGER = re.compile(r"-?[0-9]+")
_NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?")
_BOOLEANS = {"true": True, "false": False}


class FormError(ValueError):
    """The form keys contradict each other or are malformed."""


def decode_form(flat: dict[str, Any], schema: dict[str, Any]) -> Any:
    """Turn flat form fields into the nested, typed body the schema describes."""
    tree: dict[str, Any] = {}
    for key, value in flat.items():
        match = _KEY.fullmatch(key)
        if match is None:
            raise FormError(f"malformed form key {key!r}")
        path = [match[1], *re.findall(r"\[([^\[\]]*)\]", match[2])]
        if path[-1] == "" and not isinstance(value, list):
            value = [value]  # `expand[]=a` is a list even with one item
        if path[-1] == "":
            path.pop()
        if "" in path:
            raise FormError(f"unsupported form key {key!r}")
        _insert(tree, path, value, key)
    return _convert(tree, schema)


def _insert(tree: dict[str, Any], path: list[str], value: Any, key: str) -> None:
    for part in path[:-1]:
        tree = tree.setdefault(part, {})
        if not isinstance(tree, dict):
            raise FormError(f"form key {key!r} conflicts with another field")
    if path[-1] in tree:
        raise FormError(f"form key {key!r} conflicts with another field")
    tree[path[-1]] = value


def _convert(value: Any, schema: Any) -> Any:
    if not isinstance(schema, dict):
        return value
    for keyword in ("anyOf", "oneOf"):
        if keyword in schema:
            return _first_valid(value, schema[keyword])
    kind = schema.get("type")
    if isinstance(kind, list):
        return _first_valid(value, [{**schema, "type": one} for one in kind])
    if isinstance(value, dict):
        if kind == "array":
            return _as_list(value, schema.get("items"))
        known, other = schema.get("properties") or {}, schema.get("additionalProperties")
        return {name: _convert(item, known.get(name, other)) for name, item in value.items()}
    if isinstance(value, list):
        return [_convert(item, schema.get("items")) for item in value] if kind == "array" else value
    text = str(value)
    if kind == "integer" and _INTEGER.fullmatch(text):
        return int(text)
    if kind == "number" and _NUMBER.fullmatch(text) and math.isfinite(float(text)):
        return int(text) if _INTEGER.fullmatch(text) else float(text)
    if kind == "boolean":
        return _BOOLEANS.get(text, text)
    return text


def _as_list(value: dict[str, Any], items: Any) -> Any:
    """`{"0": a, "1": b}` -> `[a, b]`; anything but 0..n-1 is not a list."""
    if set(value) != {str(index) for index in range(len(value))}:
        return value
    return [_convert(value[str(index)], items) for index in range(len(value))]


def _first_valid(value: Any, schemas: list[Any]) -> Any:
    for schema in schemas:
        converted = _convert(value, schema)
        if jsonschema.Draft202012Validator(schema).is_valid(converted):
            return converted
    return value
