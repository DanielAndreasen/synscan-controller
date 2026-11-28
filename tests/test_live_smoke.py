"""Live smoke test against a REAL SynScan mount — slow, skipped by default.

This is the only test in the suite that talks to real hardware.  It runs the
full basic flow against the mount behind a SynScan WiFi adapter in *station
mode* on your LAN:

1. **connect** (protocol dialect auto-detected from the ``:V#`` reply,
   site + local time pushed, as every ``connect`` does),
2. read **version** + **status** and sanity-check the values,
3. one **goto** to a safe bright target (a catalog star that is up right
   now, picked with :func:`synscan_controller.align.select_alignment_stars`
   — same bright-star catalog as ``align``), waiting for arrival,
4. **park** (stop tracking, slew home, wait for arrival) and disconnect.

It is marked ``pytest.mark.slow`` and **skipped by default** (see
``tests/conftest.py``), so the headless suite never touches hardware and
``-m "not slow"`` deselects it entirely.

How to run it against real hardware
-----------------------------------

1. Join the SynScan WiFi adapter to your LAN (station mode) and make the
   mount's host known to the controller — any of:

   - ``synscan-controller discover --save`` (scans the LAN and writes the
     found host/port/transport to ``~/.config/synscan-controller/config.toml``),
   - set ``host = "192.168.x.y"`` in that config.toml by hand
     (``--config PATH`` / ``$SYNSCAN_CONTROLLER_CONFIG`` also work),
   - or export ``SYNSCAN_CONTROLLER_HOST=192.168.x.y`` (overrides the host
     just for the test).

2. Enable the slow tests and run, e.g.::

     SYNSCAN_LIVE_TEST=1 uv run pytest tests/test_live_smoke.py -q
     # or equivalently:
     uv run pytest tests/test_live_smoke.py -q --run-slow
     # or the whole suite including live tests:
     SYNSCAN_LIVE_TEST=1 uv run pytest -q -n auto

Without ``SYNSCAN_LIVE_TEST=1`` / ``--run-slow`` the test is skipped; with
``-m "not slow"`` it is not even collected.

The slews are real, so generous timeouts are used (:data:`SLEW_TIMEOUT`);
expect the test to take minutes.  The mount must be free to move — run it
somewhere the tube can slew without hitting anything.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from synscan_controller.align import select_alignment_stars
from synscan_controller.config import Config, load_config
from synscan_controller.link import LinkError, build_client
from synscan_controller.link.client import TRACKING_MODES

pytestmark = pytest.mark.slow

#: Environment variable overriding the mount host for the live test only
#: (on top of the host from the real config.toml).
ENV_HOST = "SYNSCAN_CONTROLLER_HOST"

#: Poll interval while waiting for a real slew to finish (seconds).
POLL_INTERVAL = 2.0
#: Generous timeout for one real slew (goto or park): a mount can take
#: several minutes to cross the sky.
SLEW_TIMEOUT = 900.0


def _live_config(real_config_path: Path) -> Config:
    """Config for the live test: the user's real config.toml if it exists
    (``real_config_path`` is the pre-isolation path from the conftest),
    else defaults; ``$SYNSCAN_CONTROLLER_HOST`` overrides the host.

    Never writes a config file: a missing real config just falls back to the
    default ``Config()`` (AP-mode host, default site).
    """
    config = load_config(real_config_path) if real_config_path.exists() else Config()
    host = os.environ.get(ENV_HOST, "").strip()
    if host:
        config = replace(config, host=host)
    return config


@pytest.fixture
def live_config(real_config_path: Path) -> Config:
    return _live_config(real_config_path)


def test_live_smoke_connect_status_goto_park(live_config: Config) -> None:
    """Connect (autodetect), read version + status, goto one safe bright
    star, park.  Skipped unless SYNSCAN_LIVE_TEST=1 or --run-slow."""
    client = build_client(live_config)
    client.connect()  # dialect autodetect via :V#, site + time pushed
    try:
        # -- connect + version + status ------------------------------------
        assert client.is_connected
        assert client.dialect_name in ("v3", "v4")  # auto-detected at connect
        assert live_config.host in client.link_description()
        version = client.get_version()  # e.g. "4.37.7" (major.minor.patch)
        assert version and version.count(".") == 2
        status = client.get_status()
        assert 0.0 <= status.ra_hours < 24.0
        assert -90.0 <= status.dec_deg <= 90.0
        assert status.tracking_mode in TRACKING_MODES
        assert status.alignment_stars >= 0
        assert not status.slewing

        # -- one goto to a safe bright target -------------------------------
        # A catalog bright star that is up right now (altitude >= 20 deg at
        # the configured site) — same selection as the `align` command.
        site = live_config.site
        star = select_alignment_stars(
            1,
            now_utc=datetime.now(UTC),
            latitude=site.latitude,
            longitude_east=site.longitude,
        )[0]
        client.goto(star.ra_hours, star.dec_deg)
        arrived = client.wait_for_arrival(
            poll_interval=POLL_INTERVAL, timeout=SLEW_TIMEOUT
        )
        assert not arrived.slewing  # goto completed

        # -- park ------------------------------------------------------------
        parked = client.park(poll_interval=POLL_INTERVAL, timeout=SLEW_TIMEOUT)
        assert parked.parked is True
        assert not parked.slewing
        assert parked.tracking_mode == 0  # park stops tracking
    finally:
        try:
            client.disconnect()
        except LinkError:
            pass
