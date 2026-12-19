"""Smoke tests for Phase 0 package layout and CLI baseline."""

from typer.testing import CliRunner

from patchwright import __version__
from patchwright.cli import app

runner = CliRunner()


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert f"patchwright {__version__}" in result.stdout


def test_subcommands_registered() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("run", "scan", "apply", "verify", "registry", "bench"):
        assert cmd in result.stdout
