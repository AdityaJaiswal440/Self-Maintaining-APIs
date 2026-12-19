"""API version pin detection (AST + config files) and ISO-date/version comparator."""

from __future__ import annotations

import ast
import json
import re
import tomllib
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from packaging.version import InvalidVersion, Version

from patchwright.schemas import DetectedApiPin
from patchwright.scoping.versions import iter_repo_files

_PIN_KEY_RE = re.compile(r"(?i)^(stripe[-_]?version|api[-_]?version|x[-_]?api[-_]?version)$")
_PIN_EXPR_RE = re.compile(r"^(<=|>=|<|>|==)\s*(\d{4}-\d{2}-\d{2}|\d+(?:\.\d+)*)$")
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\.[A-Za-z0-9_-]+)?$")
_VERSION_LIKE_VALUE_RE = re.compile(r"^(?:v?\d+(?:\.\d+)*|\d{4}-\d{2}-\d{2}(?:\.[A-Za-z0-9_-]+)?)$")

_HEADER_CANONICAL = {
    "stripe-version": "Stripe-Version",
    "stripe_version": "Stripe-Version",
    "api-version": "X-API-Version",
    "api_version": "X-API-Version",
    "x-api-version": "X-API-Version",
    "x_api_version": "X-API-Version",
}


def _canonical_header(raw_key: str) -> str:
    lowered = raw_key.lower()
    return _HEADER_CANONICAL.get(lowered, raw_key)


def _str_literal(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return "<dynamic>"


def _scan_python_pins(py_path: Path, rel_path: str) -> list[DetectedApiPin]:
    try:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError):
        return []

    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                asname = alias.asname or alias.name.split(".")[0]
                aliases[asname] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                asname = alias.asname or alias.name
                aliases[asname] = f"{node.module}.{alias.name}"

    pins: list[DetectedApiPin] = []
    for node in ast.walk(tree):
        # 1. stripe.api_version = "2022-11-15" (or alias st.api_version = ...)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "api_version"
                    and isinstance(target.value, ast.Name)
                    and aliases.get(target.value.id, "").split(".")[0] == "stripe"
                ):
                    pins.append(
                        DetectedApiPin(
                            header="Stripe-Version",
                            value=_str_literal(node.value),
                            file=rel_path,
                            line=node.lineno,
                        )
                    )
        # 2. StripeClient(..., stripe_version="...") or headers={"Stripe-Version": "..."}
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg in {"stripe_version", "api_version"}:
                    header = "Stripe-Version" if kw.arg == "stripe_version" else "X-API-Version"
                    pins.append(
                        DetectedApiPin(
                            header=header,
                            value=_str_literal(kw.value),
                            file=rel_path,
                            line=node.lineno,
                        )
                    )
        # 3. Dict literal {"Stripe-Version": "2022-11-15"} / {"X-API-Version": ...}
        elif isinstance(node, ast.Dict):
            for key_node, val_node in zip(node.keys, node.values, strict=False):
                if (
                    isinstance(key_node, ast.Constant)
                    and isinstance(key_node.value, str)
                    and _PIN_KEY_RE.match(key_node.value)
                ):
                    if (
                        isinstance(val_node, ast.Constant)
                        and isinstance(val_node.value, str)
                        and not _VERSION_LIKE_VALUE_RE.match(val_node.value.strip())
                    ):
                        continue
                    pins.append(
                        DetectedApiPin(
                            header=_canonical_header(key_node.value),
                            value=_str_literal(val_node),
                            file=rel_path,
                            line=key_node.lineno,
                        )
                    )
    return pins


def _scan_env_pins(env_path: Path, rel_path: str) -> list[DetectedApiPin]:
    pins: list[DetectedApiPin] = []
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return pins

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        if not _PIN_KEY_RE.match(key):
            continue
        cleaned = val.split("#", 1)[0].strip().strip('"').strip("'")
        pins.append(
            DetectedApiPin(
                header=_canonical_header(key),
                value=cleaned or "<dynamic>",
                file=rel_path,
                line=idx,
            )
        )
    return pins


def _walk_mapping_pins(
    data: Any,
    rel_path: str,
    pins: list[DetectedApiPin],
) -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(k, str) and _PIN_KEY_RE.match(k) and isinstance(v, (str, int, float)):
                pins.append(
                    DetectedApiPin(
                        header=_canonical_header(k),
                        value=str(v),
                        file=rel_path,
                        line=1,
                    )
                )
            else:
                _walk_mapping_pins(v, rel_path, pins)
    elif isinstance(data, list):
        for item in data:
            _walk_mapping_pins(item, rel_path, pins)


def collect_api_pins(repo_root: Path) -> list[DetectedApiPin]:
    """Scan Python source, .env*, YAML, JSON, and TOML files for pinned API versions."""
    root = repo_root.resolve()
    pins: list[DetectedApiPin] = []

    for fpath in iter_repo_files(root):
        try:
            rel = str(fpath.relative_to(root))
        except ValueError:
            rel = fpath.name
        name = fpath.name
        if name.endswith(".py"):
            pins.extend(_scan_python_pins(fpath, rel))
        elif name == ".env" or name.startswith(".env."):
            pins.extend(_scan_env_pins(fpath, rel))
        elif name.endswith((".yaml", ".yml")):
            try:
                loaded = yaml.safe_load(fpath.read_text(encoding="utf-8"))
                _walk_mapping_pins(loaded, rel, pins)
            except (OSError, yaml.YAMLError):
                pass
        elif name.endswith(".json") and name != "Pipfile.lock":
            try:
                loaded = json.loads(fpath.read_text(encoding="utf-8"))
                _walk_mapping_pins(loaded, rel, pins)
            except (OSError, json.JSONDecodeError):
                pass
        elif name.endswith(".toml") and name not in {"uv.lock", "poetry.lock"}:
            try:
                loaded = tomllib.loads(fpath.read_text(encoding="utf-8"))
                _walk_mapping_pins(loaded, rel, pins)
            except (OSError, tomllib.TOMLDecodeError):
                pass
    return pins


def _apply_cmp(lhs: Any, op: str, rhs: Any) -> bool:
    if op == "<":
        return bool(lhs < rhs)
    if op == "<=":
        return bool(lhs <= rhs)
    if op == ">":
        return bool(lhs > rhs)
    if op == ">=":
        return bool(lhs >= rhs)
    if op == "==":
        return bool(lhs == rhs)
    return False


def compare_api_version_pin(pin_value: str, affected_if: str) -> bool | None:
    """
    Evaluate an API version pin against an ApiVersionPin comparator expression.

    Returns True if affected, False if provably safe/outside range, or None if
    pin_value is dynamic/unparseable (indicating UNCERTAIN).
    """
    match = _PIN_EXPR_RE.match(affected_if.strip())
    if not match:
        return None
    op, rhs = match.group(1), match.group(2)
    val = pin_value.strip()
    if not val or val == "<dynamic>":
        return None

    # ISO-8601 date comparison (e.g., Stripe-Version: "2022-11-15" or "2024-09-30.acacia")
    if _ISO_DATE_RE.match(rhs):
        m_val = _ISO_DATE_RE.match(val)
        if not m_val:
            return None
        try:
            return _apply_cmp(date.fromisoformat(m_val.group(1)), op, date.fromisoformat(rhs))
        except ValueError:
            return None

    # Numeric/semver version comparison
    try:
        return _apply_cmp(Version(val), op, Version(rhs))
    except InvalidVersion:
        return None
