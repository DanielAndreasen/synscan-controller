"""Smoke test: the CLI responds to --help with usage."""

import pytest

from synscan_controller.cli import main


def test_cli_help_prints_usage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "usage: synscan-controller" in out
