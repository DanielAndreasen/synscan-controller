# synscan-controller

Controller for Sky-Watcher SynScan mounts (EQMOD protocol over the SynScan
WiFi adapter).

## Usage

```sh
synscan-controller connect      # open link (TCP :4030, UDP :11880 fallback),
                                # push site lat/lon/timezone + local time, show version
synscan-controller status       # RA/Dec, tracking state+rate, parked, alignment, slewing
synscan-controller goto 12.5 45.5  # slew to RA 12.5 h, Dec +45.5 deg (waits for arrival)
synscan-controller align 2      # 2-star alignment: slews to each bright star (chosen by
                                # sidereal time), you center it and press Enter, it syncs
synscan-controller nudge N      # directional slew (N/S/E/W) for centering at ~sidereal
                                # rate; runs until 'stop' (or a goto/another nudge)
synscan-controller nudge E 2 --rate 150
                                # hold an E slew at 150 arcsec/s for 2 s, then auto-stop
synscan-controller stop         # immediately halt all motion (aborts any slew/goto)
synscan-controller track off    # disable tracking (:T chr(0)#)
synscan-controller track on     # enable tracking (current mode; equatorial if off)
synscan-controller track rate lunar
                                # set a named tracking rate, sidereal/lunar/solar
                                # (v4 only: :GTxxxxxx#; v3 has no rate command)
synscan-controller park         # stop tracking + slew to home (Az 0, Alt 90), wait
synscan-controller unpark       # re-enable tracking at the current mode
synscan-controller raw ':GR#'   # raw SynScan command passthrough
synscan-controller disconnect   # close the link
```

Configuration lives at `~/.config/synscan-controller/config.toml` (honours
`$XDG_CONFIG_HOME`; override with `--config PATH` or `$SYNSCAN_CONTROLLER_CONFIG`):
host/port/udp_port/transport (TCP :4030 primary, UDP :11880 fallback), reply
timeout, `protocol = "auto"|"v3"|"v4"` (SynScan dialect — `auto` detects it
from the `:V#` reply at connect; see `docs/adr/0001-protocol-dialect-autodetect.md`),
and the site (latitude, longitude, IANA timezone) that is pushed to the mount
on every connect.

## Development

Managed with [uv](https://docs.astral.sh/uv/). Requires Python 3.14 (uv
auto-installs it per `requires-python`).

```sh
uv sync                          # create .venv + install dev deps
uv run pytest -q -n auto         # run the test suite (pytest-xdist)
uv run synscan-controller --help # CLI smoke check
uv tool run ruff check           # lint
uv tool run ty check             # typecheck
```

Layout: src layout (`src/synscan_controller/`), tests in `tests/`. CI
(`.github/workflows/ci.yml`) runs the same commands on push and PR.

### Live smoke test against real hardware (slow, skipped by default)

`tests/test_live_smoke.py` is an end-to-end smoke test against a **real**
mount (SynScan WiFi adapter in station mode on your LAN): connect with
protocol-dialect autodetect, read version + status, one `goto` to a safe
bright star (a catalog star that is up right now), then `park`. It is marked
`pytest.mark.slow` and **skipped by default** — the headless suite never
touches hardware, and `-m "not slow"` deselects it entirely.

To run it against real hardware:

1. Make the mount's host known to the controller — any of:
   - `synscan-controller discover --save` (scans the LAN and writes the
     found host/port/transport to `~/.config/synscan-controller/config.toml`),
   - set `host = "192.168.x.y"` in that config.toml by hand (`--config PATH`
     or `$SYNSCAN_CONTROLLER_CONFIG` also work),
   - or export `SYNSCAN_CONTROLLER_HOST=192.168.x.y` (overrides the host for
     the test only).
2. Enable the slow tests and run:

   ```sh
   SYNSCAN_LIVE_TEST=1 uv run pytest tests/test_live_smoke.py -q
   # or equivalently:
   uv run pytest tests/test_live_smoke.py -q --run-slow
   # or the whole suite including the live test:
   SYNSCAN_LIVE_TEST=1 uv run pytest -q -n auto
   ```

   Without `SYNSCAN_LIVE_TEST=1` / `--run-slow` the test is skipped; the
   slews are real, so expect it to take minutes, and only run it where the
   mount can move freely.

