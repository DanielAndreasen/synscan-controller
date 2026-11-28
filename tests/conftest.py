"""Shared test fixtures and the slow-test gate.

Fixtures isolate the config dir and reset the CLI session for every test.

Slow tests (``pytest.mark.slow`` — currently the live hardware smoke test in
``tests/test_live_smoke.py``) are **skipped by default** so the headless
suite never touches real hardware.  They only run when explicitly enabled:

* ``SYNSCAN_LIVE_TEST=1`` in the environment, or
* ``--run-slow`` on the pytest command line.

Deselecting them with ``-m "not slow"`` also works (and wins over both
enablers, since deselection happens before this hook runs).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from synscan_controller import cli

#: Environment variable that enables slow (live hardware) tests.
ENV_LIVE_TEST = "SYNSCAN_LIVE_TEST"

#: Environment variable holding the *real* (pre-isolation) config file path,
#: preserved for the live smoke test, which needs the user's actual
#: config.toml when run against real hardware.
ENV_REAL_CONFIG_PATH = "SYNSCAN_TEST_REAL_CONFIG_PATH"

#: Values of ``SYNSCAN_LIVE_TEST`` that count as "disabled" (anything else
#: enables the slow tests).
_DISABLED_VALUES = {"", "0", "false", "no"}


def live_tests_enabled() -> bool:
    """Whether slow tests were explicitly enabled (env var; the
    ``--run-slow`` flag is OR-ed in by :func:`pytest_collection_modifyitems`)."""
    return os.environ.get(ENV_LIVE_TEST, "").strip().lower() not in _DISABLED_VALUES


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-slow",
        action="store_true",
        default=False,
        help="run slow tests (live hardware, e.g. tests/test_live_smoke.py); "
        f"equivalent to {ENV_LIVE_TEST}=1",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-slow") or live_tests_enabled():
        return
    skip_slow = pytest.mark.skip(
        reason=(
            "slow test (real hardware): skipped by default; enable with "
            f"{ENV_LIVE_TEST}=1 or --run-slow"
        )
    )
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip_slow)


@pytest.fixture(autouse=True)
def _isolated_config_home(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Point XDG_CONFIG_HOME at a tmp dir so tests never touch ~/.config.

    The real config file path (``$SYNSCAN_CONTROLLER_CONFIG`` if set, else
    the real XDG default) is stashed in ``$SYNSCAN_TEST_REAL_CONFIG_PATH``
    first, so the live smoke test can still load the user's actual
    config.toml when it runs against real hardware.
    """
    env_config = os.environ.get("SYNSCAN_CONTROLLER_CONFIG")
    if env_config is not None:
        real_config = str(Path(env_config).expanduser())
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
        real_config = str(base / "synscan-controller" / "config.toml")
    monkeypatch.setenv(ENV_REAL_CONFIG_PATH, real_config)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("SYNSCAN_CONTROLLER_CONFIG", raising=False)


@pytest.fixture
def real_config_path() -> Path:
    """The user's real (pre-isolation) config.toml path, for the live test."""
    return Path(os.environ[ENV_REAL_CONFIG_PATH])


@pytest.fixture(autouse=True)
def _reset_cli_session():
    cli.reset_session()
    yield
    cli.reset_session()
