"""A recorder that did not run properly must be visible, not look like "no traffic"."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from patchwright import cli
from patchwright.verify import docker_sandbox, l3_contract
from patchwright.verify.env_prep import create_sandbox_venv
from patchwright.verify.l3_contract import RecorderError, run_recorded_http_in_sandbox

ENTRY = {"method": "POST", "url": "https://api.stripe.com/v1/invoices", "body": {"customer": "c"}}


def fake_sandbox(
    monkeypatch: pytest.MonkeyPatch, *, exit_code: int, marker: bool, entries: list[dict]
) -> None:
    """Replaces the container: writes what the plugin would have written, then exits."""

    def run_tests(name, image, repo, venv, log_dir, writable_copy, **options):
        out = next(host for host, inside, _ in options["extra_mounts"] if inside == "/rec")
        if marker:
            (out / "recorded_http.jsonl.started").write_text("{}", encoding="utf-8")
        lines = "".join(json.dumps(entry) + "\n" for entry in entries)
        (out / "recorded_http.jsonl").write_text(lines, encoding="utf-8")
        log = Path(log_dir) / f"{name}.log"
        log.write_text("some output\nINTERNALERROR> boom\n", encoding="utf-8")
        return docker_sandbox.Execution(
            name=name, command=[], exit_code=exit_code, timed_out=exit_code == 124,
            seconds=0.1, writable_copy=writable_copy, log_path=str(log),
        )  # fmt: skip

    image = docker_sandbox.SandboxImage("sha256:abc", "3.11", "aarch64-unknown-linux-gnu")
    monkeypatch.setattr(l3_contract.docker_sandbox, "find_image", lambda: image)
    monkeypatch.setattr(l3_contract.docker_sandbox, "run_tests", run_tests)


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    (tmp_path / "target-sandbox-venv").mkdir()
    return tmp_path


@pytest.mark.parametrize("exit_code", [0, 1, 5], ids=["passed", "tests-failed", "no-tests"])
def test_marker_and_normal_exit_without_traffic_is_fine(
    exit_code: int, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sandbox(monkeypatch, exit_code=exit_code, marker=True, entries=[])
    assert cli.collect_recorded_requests(Path("/wt"), run_dir) == ([], [])


@pytest.mark.parametrize("exit_code", [0, 1, 5])
def test_missing_marker_is_a_warning(
    exit_code: int, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sandbox(monkeypatch, exit_code=exit_code, marker=False, entries=[])
    requests, warnings = cli.collect_recorded_requests(Path("/wt"), run_dir)
    assert requests == []
    assert len(warnings) == 1 and "never started" in warnings[0] and "boom" in warnings[0]


@pytest.mark.parametrize(
    "exit_code", [2, 3, 4, 124, 137], ids=["interrupted", "internal", "usage", "timeout", "killed"]
)
def test_abnormal_exit_is_a_warning_and_keeps_what_was_recorded(
    exit_code: int, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kept because a bad request seen before the crash must still block."""
    fake_sandbox(monkeypatch, exit_code=exit_code, marker=True, entries=[ENTRY])
    requests, warnings = cli.collect_recorded_requests(Path("/wt"), run_dir)
    assert requests == [ENTRY]
    assert len(warnings) == 1 and str(exit_code) in warnings[0]


def test_marker_of_an_earlier_run_does_not_count(
    run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = run_dir / "l3_recorder" / "recorded_http.jsonl.started"
    old.parent.mkdir()
    old.write_text("{}", encoding="utf-8")
    fake_sandbox(monkeypatch, exit_code=0, marker=False, entries=[])
    _, warnings = cli.collect_recorded_requests(Path("/wt"), run_dir)
    assert warnings


def test_incomplete_recording_never_counts_as_coverage() -> None:
    """Good recordings of a broken run are ignored for coverage; bad ones still fail the call."""
    good = l3_contract.ContractCheck(call_id="a", method="recorded_http", ok=True)
    bad = l3_contract.ContractCheck(call_id="a", method="recorded_http", ok=False)
    decide = l3_contract._recording_decides_coverage
    assert decide([good], "a") is True
    assert decide([good], "a", complete=False) is None
    assert decide([good, bad], "a", complete=False) is False


# ---------- real container ----------
@pytest.fixture(scope="module")
def sandbox_venv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    try:
        image = docker_sandbox.find_image()
    except (docker_sandbox.SandboxError, OSError) as exc:
        pytest.skip(f"Docker or the patchwright-sandbox:1 image is not available: {exc}")
    root = tmp_path_factory.mktemp("recorder-venv")
    requirements = root / "requirements.txt"
    requirements.write_text("stripe==17.2.0\npytest==8.3.5\n", encoding="utf-8")
    return create_sandbox_venv(
        root / "venv", requirements, image.python_version, image.uv_platform,
        ("stripe", "17.2.0"), Path(sys.executable), root, root / "install.log",
    )  # fmt: skip


def repo_with(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    return repo


STRIPE_TEST = (
    'import stripe\n\nstripe.api_key = "k"\n\n\ndef test_a():\n'
    '    stripe.PaymentIntent.create(amount=5, currency="usd")\n'
)


@pytest.mark.parametrize(
    ("files", "count"),
    [({"test_a.py": STRIPE_TEST}, 1), ({"test_a.py": "def test_a():\n    pass\n"}, 0), ({}, 0)],
    ids=["traffic", "no-traffic", "no-tests"],
)
def test_healthy_recorder_in_docker(
    files: dict[str, str], count: int, tmp_path: Path, sandbox_venv: Path
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    assert len(run_recorded_http_in_sandbox(repo_with(tmp_path, files), sandbox_venv, run)) == count


def test_crashing_plugin_in_docker_is_reported(
    tmp_path: Path, sandbox_venv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "patchwright"
    real = Path(l3_contract.__file__).resolve().parents[1] / "recorder_plugin"
    shutil.copytree(real, package / "recorder_plugin")
    plugin = package / "recorder_plugin" / "patchwright_recorder.py"
    text = plugin.read_text(encoding="utf-8")
    head = "def pytest_configure(config: Any) -> None:\n"
    assert head in text
    plugin.write_text(text.replace(head, head + '    raise RuntimeError("x")\n'), encoding="utf-8")
    monkeypatch.setattr(l3_contract, "__file__", str(package / "verify" / "l3_contract.py"))
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(RecorderError, match="never started"):
        run_recorded_http_in_sandbox(
            repo_with(tmp_path, {"test_a.py": STRIPE_TEST}), sandbox_venv, run
        )


def test_crashing_conftest_in_docker_is_reported(tmp_path: Path, sandbox_venv: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    files = {"conftest.py": 'raise RuntimeError("boom")\n', "test_a.py": STRIPE_TEST}
    with pytest.raises(RecorderError, match="boom"):
        run_recorded_http_in_sandbox(repo_with(tmp_path, files), sandbox_venv, run)
