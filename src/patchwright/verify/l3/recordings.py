"""Record the HTTP that the tests send in the sandbox, and check it against the OpenAPI schema."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import jsonschema

from patchwright.recorder_plugin.patchwright_recorder import (
    read_recorded_requests,
    started_marker,
)
from patchwright.schemas import (
    ChangeSpec,
    ContractCheck,
)
from patchwright.verify import docker_sandbox
from patchwright.verify.l3.common import make_check
from patchwright.verify.l3.forms import FormError, decode_form

_API_HOSTS = {"openai": "api.openai.com", "stripe": "api.stripe.com"}


# pytest: all passed, some tests failed, no tests collected. Anything else did not finish.
_NORMAL_PYTEST_EXITS = frozenset({0, 1, 5})


class RecorderError(Exception):
    """The HTTP recorder did not run properly. `requests` is what it saw before that."""

    def __init__(self, message: str, requests: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.requests = requests


def _is_spec_endpoint(entry: dict[str, Any], spec: ChangeSpec) -> bool:
    """Same host, method and whole path. `{id}` in a spec path stands for one path segment."""
    delta = spec.contract_schema_delta
    if delta is None or not delta.path or not delta.http_method:
        return False
    try:
        url = urlsplit(str(entry.get("url", "")))
    except ValueError:
        return False
    parts = re.split(r"\{[^{}]*\}", delta.path)
    return (
        url.hostname == _API_HOSTS.get(spec.sdk_package, "")
        and str(entry.get("method", "")).upper() == delta.http_method.upper()
        and re.fullmatch("[^/]+".join(re.escape(part) for part in parts), url.path) is not None
    )


def _validate_recorded_requests(
    recorded: list[dict[str, Any]],
    spec: ChangeSpec,
) -> list[ContractCheck]:
    """Validate recordings of the spec's endpoint, each under its own ID `recorded_http:<n>`.

    A bad recording is a failed check, so it blocks. A good one never covers a planned call.
    """
    delta = spec.contract_schema_delta
    if not recorded or delta is None:
        return []
    checks: list[ContractCheck] = []
    for idx, entry in enumerate(recorded):
        if not _is_spec_endpoint(entry, spec):
            continue
        method = str(entry.get("method", "")).upper()
        body = entry.get("body")
        cid = f"recorded_http:{idx}"
        if isinstance(body, dict) and entry.get("encoding") == "form":
            try:
                body = decode_form(body, delta.request_body_schema or {})
            except FormError as exc:
                detail = f"Recorded form data cannot be decoded: {exc}"
                checks.append(make_check(cid, detail, method="recorded_http"))
                continue
        if not isinstance(body, dict):
            checks.append(
                make_check(
                    cid, "Recorded HTTP body is not a structured object", method="recorded_http"
                )
            )
            continue
        if delta.request_body_schema is not None:
            try:
                jsonschema.validate(instance=body, schema=delta.request_body_schema)
                checks.append(
                    make_check(
                        cid,
                        f"Recorded {method} {delta.path} matches OpenAPI schema",
                        method="recorded_http",
                        ok=True,
                    )
                )
            except jsonschema.ValidationError as exc:
                checks.append(
                    make_check(
                        cid, f"Recorded HTTP schema mismatch: {exc.message}", method="recorded_http"
                    )
                )
    return checks


def run_recorded_http_in_sandbox(
    patched_repo: Path,
    target_sandbox_venv: Path,
    run_dir: Path,
) -> list[dict[str, Any]]:
    """Run pytest inside the networkless Docker sandbox with patchwright_recorder active.

    Raises RecorderError if the plugin never started or pytest did not finish normally.
    """
    image = docker_sandbox.find_image()
    rec_plugin_dir = Path(__file__).resolve().parents[2] / "recorder_plugin"
    rec_out_dir = run_dir / "l3_recorder"
    rec_out_dir.mkdir(parents=True, exist_ok=True)
    rec_out_dir.chmod(0o777)
    host_jsonl = rec_out_dir / "recorded_http.jsonl"
    marker = started_marker(host_jsonl)
    host_jsonl.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(dir=run_dir) as tmp:
        log_dir = Path(tmp)
        execution = docker_sandbox.run_tests(
            "l3_recorded_http",
            image,
            patched_repo,
            target_sandbox_venv,
            log_dir,
            writable_copy=False,
            extra_mounts=[
                (rec_plugin_dir, "/opt/patchwright_recorder", "ro"),
                (rec_out_dir, "/rec", "rw"),
            ],
            extra_env={
                "PYTHONPATH": "/opt/patchwright_recorder",
                "PATCHWRIGHT_RECORDER_STUB": "1",
                "PATCHWRIGHT_RECORDER_OUT": "/rec/recorded_http.jsonl",
            },
            extra_pytest_args=["-p", "patchwright_recorder"],
        )
        output = " ".join(docker_sandbox.read_output(Path(execution.log_path)).split())[-300:]
    requests = read_recorded_requests(host_jsonl)
    if not marker.is_file():
        raise RecorderError(f"the recorder plugin never started; pytest said: {output}", requests)
    if execution.exit_code not in _NORMAL_PYTEST_EXITS:
        reason = f"pytest stopped abnormally (exit code {execution.exit_code})"
        raise RecorderError(f"{reason}; pytest said: {output}", requests)
    return requests
