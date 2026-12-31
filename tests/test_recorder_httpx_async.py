"""Tests for Phase 4B.4 httpx/httpx2 sync and AsyncClient HTTP recording."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import httpx

from patchwright.recorder_plugin import patchwright_recorder
from patchwright.recorder_plugin.patchwright_recorder import read_recorded_requests


def test_recorder_hooks_httpx_sync_and_async_clients(tmp_path: Path, monkeypatch) -> None:
    jsonl_out = tmp_path / "rec.jsonl"
    monkeypatch.setenv("PATCHWRIGHT_RECORDER_STUB", "1")
    monkeypatch.setenv("PATCHWRIGHT_RECORDER_OUT", str(jsonl_out))

    cfg = SimpleNamespace()
    patchwright_recorder.pytest_configure(cfg)
    try:
        with httpx.Client() as client:
            resp = client.post(
                "https://api.openai.com/v1/chat/completions",
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer sk-secret"},
            )
            assert resp.status_code == 200
            assert resp.json()["object"] == "chat.completion"

        async def _async_call() -> None:
            async with httpx.AsyncClient() as aclient:
                aresp = await aclient.post(
                    "https://api.openai.com/v1/chat/completions",
                    json={"model": "gpt-4o-mini", "messages": []},
                    headers={"Authorization": "Bearer sk-async"},
                )
                assert aresp.status_code == 200
                assert aresp.json()["id"] == "chatcmpl-rec-stub"

        asyncio.run(_async_call())
    finally:
        patchwright_recorder.pytest_unconfigure(cfg)

    entries = read_recorded_requests(jsonl_out)
    assert len(entries) == 2
    assert [e["body"]["model"] for e in entries] == ["gpt-4o", "gpt-4o-mini"]
    assert all(e["library"] == "httpx" for e in entries)
    assert all(e["headers"]["authorization"] == "<REDACTED>" for e in entries)


def test_recorder_hooks_httpx2_when_present(tmp_path: Path, monkeypatch) -> None:
    # Provide an isolated `httpx2` alias module backed by httpx classes on a test copy
    httpx2_mod = types.ModuleType("httpx2")

    class _SyncClient(httpx.Client):
        pass

    class _AsyncClient(httpx.AsyncClient):
        pass

    httpx2_mod.Client = _SyncClient  # type: ignore[attr-defined]
    httpx2_mod.AsyncClient = _AsyncClient  # type: ignore[attr-defined]
    httpx2_mod.Response = httpx.Response  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpx2", httpx2_mod)
    importlib.invalidate_caches()

    jsonl_out = tmp_path / "rec2.jsonl"
    monkeypatch.setenv("PATCHWRIGHT_RECORDER_STUB", "1")
    monkeypatch.setenv("PATCHWRIGHT_RECORDER_OUT", str(jsonl_out))

    cfg = SimpleNamespace()
    patchwright_recorder.pytest_configure(cfg)
    try:
        with httpx2_mod.Client() as c2:
            r2 = c2.post(
                "https://api.openai.com/v1/chat/completions",
                json={"model": "gpt-4o", "messages": []},
            )
            assert r2.status_code == 200

        async def _run_async() -> None:
            async with httpx2_mod.AsyncClient() as ac2:
                ar2 = await ac2.post(
                    "https://api.openai.com/v1/chat/completions",
                    json={"model": "gpt-4o-async2", "messages": []},
                )
                assert ar2.status_code == 200

        asyncio.run(_run_async())
    finally:
        patchwright_recorder.pytest_unconfigure(cfg)

    entries = read_recorded_requests(jsonl_out)
    assert len(entries) == 2
    assert all(e["library"] == "httpx2" for e in entries)
    assert [e["body"]["model"] for e in entries] == ["gpt-4o", "gpt-4o-async2"]
