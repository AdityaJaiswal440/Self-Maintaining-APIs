"""The --full-verify path runs the HTTP recorder and reports when it breaks."""

from pathlib import Path

import pytest

from patchwright import cli


def test_recorded_requests_are_returned_and_use_the_l2_target_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "target-sandbox-venv").mkdir()
    seen: dict = {}

    def fake(patched_repo, venv, run_dir):
        seen.update(repo=patched_repo, venv=venv, run_dir=run_dir)
        return [{"method": "POST", "url": "u", "body": {"a": 1}}]

    monkeypatch.setattr(cli, "run_recorded_http_in_sandbox", fake)
    requests, warnings = cli.collect_recorded_requests(Path("/wt"), tmp_path)
    assert requests == [{"method": "POST", "url": "u", "body": {"a": 1}}]
    assert warnings == []
    assert seen["venv"] == tmp_path / "target-sandbox-venv"


def test_no_traffic_is_fine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "target-sandbox-venv").mkdir()
    monkeypatch.setattr(cli, "run_recorded_http_in_sandbox", lambda *a: [])
    assert cli.collect_recorded_requests(Path("/wt"), tmp_path) == ([], [])


def test_recorder_failure_is_a_warning_and_gives_no_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "target-sandbox-venv").mkdir()

    def boom(*args):
        raise RuntimeError("docker exploded")

    monkeypatch.setattr(cli, "run_recorded_http_in_sandbox", boom)
    requests, warnings = cli.collect_recorded_requests(Path("/wt"), tmp_path)
    assert requests == []
    assert len(warnings) == 1 and "docker exploded" in warnings[0]


def test_missing_sandbox_venv_is_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "run_recorded_http_in_sandbox", lambda *a: pytest.fail("ran"))
    requests, warnings = cli.collect_recorded_requests(Path("/wt"), tmp_path)
    assert requests == [] and "sandbox venv" in warnings[0]
