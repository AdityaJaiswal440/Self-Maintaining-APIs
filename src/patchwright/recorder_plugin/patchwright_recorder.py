"""Zero-dependency pytest plugin that records/stubs outbound OpenAI/Stripe HTTP requests offline."""

from __future__ import annotations

import json
import os
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

_TARGET_HOSTS = ("api.openai.com", "api.stripe.com")
_SECRET_HEADERS = frozenset({"authorization", "x-api-key", "api-key"})


def _is_target_url(url: str) -> bool:
    try:
        return urlsplit(url).hostname in _TARGET_HOSTS
    except ValueError:
        return False


def _scrub_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    if not headers:
        return {}
    clean: dict[str, str] = {}
    for k, v in headers.items():
        ks = str(k)
        if ks.lower() in _SECRET_HEADERS:
            clean[ks] = "<REDACTED>"
        else:
            clean[ks] = str(v)
    return clean


def _decode_body(body: Any, content_type: str = "") -> Any:
    if body is None:
        return {}
    if isinstance(body, dict):
        return body
    if isinstance(body, bytes):
        raw = body.decode("utf-8", errors="replace")
    else:
        raw = str(body)
    stripped = raw.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") or "json" in content_type.lower():
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass
    if "=" in stripped:
        parsed = parse_qs(stripped, keep_blank_values=True)
        return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}
    return {"_raw": stripped}


def _body_encoding(body: Any, content_type: str = "") -> str:
    """"json" if the body was sent as JSON, else "form" (where every value is text)."""
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    looks_like_json = isinstance(body, str) and body.lstrip().startswith("{")
    return "json" if looks_like_json or "json" in content_type.lower() else "form"


def _canned_payload_for(url: str) -> dict[str, Any]:
    if "api.openai.com" in url:
        return {
            "id": "chatcmpl-rec-stub",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "patchwright-stub"},
                    "finish_reason": "stop",
                }
            ],
        }
    if "/payment_intents" in url:
        return {"id": "pi_rec_stub", "object": "payment_intent", "status": "succeeded", "amount": 100}
    if "/invoices" in url:
        return {"id": "in_rec_stub", "object": "invoice", "status": "draft"}
    if "/customers" in url:
        return {"id": "cus_rec_stub", "object": "customer"}
    return {"id": "rec_stub", "object": "stripe_object"}


def _record_entry(out_path: str, entry: dict[str, Any]) -> None:
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def started_marker(jsonl_path: Path) -> Path:
    """File the plugin writes once its hooks are active. Without it, "no traffic" means nothing."""
    return jsonl_path.with_name(jsonl_path.name + ".started")


def read_recorded_requests(jsonl_path: Path) -> list[dict[str, Any]]:
    """Read recorded HTTP entries emitted by patchwright_recorder."""
    if not jsonl_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        entries.append(json.loads(line))
    return entries


def pytest_configure(config: Any) -> None:
    """Install offline HTTP recording/stub hooks on requests/httpx when enabled via env vars."""
    out_path = os.environ.get("PATCHWRIGHT_RECORDER_OUT", "").strip()
    stub_mode = os.environ.get("PATCHWRIGHT_RECORDER_STUB", "").strip() == "1"
    if not out_path or not stub_mode:
        return

    restore_callbacks: list[Any] = []

    try:
        import requests

        orig_request = requests.Session.request

        @wraps(orig_request)
        def _wrapped_requests_request(self: Any, method: str, url: str, **kwargs: Any) -> Any:
            if _is_target_url(str(url)):
                headers = kwargs.get("headers") or {}
                ct = ""
                if isinstance(headers, dict):
                    ct = str(headers.get("Content-Type") or headers.get("content-type") or "")
                body_obj = (
                    kwargs["json"]
                    if kwargs.get("json") is not None
                    else _decode_body(kwargs.get("data"), content_type=ct)
                )
                _record_entry(
                    out_path,
                    {
                        "library": "requests",
                        "method": str(method).upper(),
                        "url": str(url),
                        "headers": _scrub_headers(headers if isinstance(headers, dict) else {}),
                        "body": body_obj,
                        "encoding": "json"
                        if kwargs.get("json") is not None
                        else _body_encoding(kwargs.get("data"), ct),
                    },
                )
                resp = requests.Response()
                resp.status_code = 200
                resp.url = str(url)
                resp._content = json.dumps(_canned_payload_for(str(url))).encode("utf-8")
                resp.headers["Content-Type"] = "application/json"
                return resp
            return orig_request(self, method, url, **kwargs)

        requests.Session.request = _wrapped_requests_request  # type: ignore[method-assign]
        restore_callbacks.append(lambda: setattr(requests.Session, "request", orig_request))
    except ImportError:
        pass

    try:
        import httpx

        orig_httpx_send = httpx.Client.send

        @wraps(orig_httpx_send)
        def _wrapped_httpx_send(self: Any, request: Any, **kwargs: Any) -> Any:
            url_str = str(request.url)
            if _is_target_url(url_str):
                hdrs = dict(request.headers)
                body_obj = _decode_body(
                    request.content, content_type=str(hdrs.get("content-type", ""))
                )
                _record_entry(
                    out_path,
                    {
                        "library": "httpx",
                        "method": str(request.method).upper(),
                        "url": url_str,
                        "headers": _scrub_headers(hdrs),
                        "body": body_obj,
                        "encoding": _body_encoding(
                            request.content, str(hdrs.get("content-type", ""))
                        ),
                    },
                )
                return httpx.Response(
                    status_code=200,
                    json=_canned_payload_for(url_str),
                    request=request,
                )
            return orig_httpx_send(self, request, **kwargs)

        httpx.Client.send = _wrapped_httpx_send  # type: ignore[method-assign]
        restore_callbacks.append(lambda: setattr(httpx.Client, "send", orig_httpx_send))
    except ImportError:
        pass

    config._patchwright_recorder_restores = restore_callbacks
    marker = started_marker(Path(out_path))
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("started\n", encoding="utf-8")


def pytest_unconfigure(config: Any) -> None:
    for restore in getattr(config, "_patchwright_recorder_restores", []):
        try:
            restore()
        except RuntimeError:
            pass
