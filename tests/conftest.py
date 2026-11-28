"""Shared test fixtures: isolate the config dir, reset the CLI session."""

from __future__ import annotations

import pytest

from synscan_controller import cli


@pytest.fixture(autouse=True)
def _isolated_config_home(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Point XDG_CONFIG_HOME at a tmp dir so tests never touch ~/.config."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("SYNSCAN_CONTROLLER_CONFIG", raising=False)


@pytest.fixture(autouse=True)
def _reset_cli_session():
    cli.reset_session()
    yield
    cli.reset_session()
