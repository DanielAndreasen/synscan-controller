[![CI](https://github.com/DanielAndreasen/synscan-controller/actions/workflows/ci.yml/badge.svg)](https://github.com/DanielAndreasen/synscan-controller/actions/workflows/ci.yml)

# synscan-controller

Headless CLI controller for **Sky-Watcher SynScan GoTo mounts** over the
**SynScan WiFi adapter** on the LAN. It speaks the SynScan serial protocol
through the adapter's network bridge — TCP :4030 (primary, AP mode) /
TCP :11882 (station/LAN mode) / UDP :11880 (fallback) — and auto-detects
the mount's protocol dialect (v3 hex / v4
ASCII) at connect time. No handset, no GUI: discover the mount on the LAN,
connect, slew, align, track and park from the shell or a script.

Pure Python, zero runtime dependencies. Work is tracked in the
[GitHub issues](https://github.com/DanielAndreasen/synscan-controller/issues).

## Install

Requires Python 3.14, managed with [uv](https://docs.astral.sh/uv/) (uv
auto-installs CPython 3.14 per `requires-python = ">=3.14,<3.15"`):

```sh
git clone git@github.com:DanielAndreasen/synscan-controller.git
cd synscan-controller
uv sync                        # create .venv + install dev deps
uv run synscan-controller --help   # console script (also: .venv/bin/synscan-controller)
```

Also runnable as `uv run python -m synscan_controller ...`. To install the
console script globally: `uv tool install .`.

## Quickstart

```sh
# 1. find the mount on the LAN and remember it in the config:
uv run synscan-controller discover --save

# 2. connect: auto-detects the protocol dialect, pushes site + time, shows version
uv run synscan-controller connect

# 3. look around:
uv run synscan-controller status

# 4. slew to RA 12.5 h, Dec +45.5 deg (waits for arrival):
uv run synscan-controller goto 12.5 45.5

# 5. when done: park (stop tracking, slew home):
uv run synscan-controller park
```

Every command opens the link from the config, does its work, and closes it —
there is no persistent daemon. `connect` is the explicit "open the link,
auto-detect the dialect, push site/time, show the firmware version" step.

## Command reference

```
synscan-controller [--config PATH] <command> ...
```

Global option: `--config PATH` selects the config file (default:
`~/.config/synscan-controller/config.toml`; see
[Configuration](#configuration)).

| Command | What it does |
|---|---|
| `discover` | scan the LAN for a SynScan endpoint (probe TCP :4030, TCP :11882, UDP :11880 with `:V#`) |
| `connect` | open the link, auto-detect the dialect, push site + local time, show version |
| `status` | RA/Dec, tracking mode+rate, parked state, alignment, slewing |
| `goto RA DEC` | slew to equatorial coordinates (RA in hours, Dec in degrees), wait for arrival |
| `align N` | 1/2/3-star alignment: slew to each chosen bright star, you center it, it syncs |
| `nudge DIR [SECONDS] [--rate ARCSEC/S]` | directional slew (N/S/E/W) for centering |
| `stop` | immediately halt all motion (aborts any slew/goto) |
| `track on` / `track off` | enable/disable tracking |
| `track rate NAME` | set a named rate: `sidereal` / `lunar` / `solar` (v4 only) |
| `park` | stop tracking + slew to home (Az 0, Alt 90), wait for arrival |
| `unpark` | re-enable tracking at the current mode |
| `raw CMD` | raw SynScan command passthrough |
| `disconnect` | close the link |

### `discover` — find the mount on the LAN

```sh
synscan-controller discover                          # scan the local interfaces' subnets
synscan-controller discover --subnet 192.168.1.0/24 # scan a specific subnet (repeatable)
synscan-controller discover --timeout 2 --workers 128
synscan-controller discover --save                   # write the found endpoint to the config
```

Probes every host on the selected subnets on **TCP :4030, TCP :11882
(station/LAN mode) and UDP :11880** with the version query `:V#`; a host counts as a mount when the reply is
well-formed (the reply shape also yields the dialect and firmware version).
Default subnets come from this machine's own network interfaces
(`ip -j addr`, with an ioctl fallback); `--subnet CIDR` overrides them
(repeatable; subnets larger than 65536 addresses are rejected). Probing is
parallel (`--workers`, default 64) with a short per-probe timeout
(`--timeout`, default 1 s). `--save` writes the found `host`/`port`/
`transport` to the config file so later commands use it. Results are sorted
by host address, TCP before UDP.

### `connect` / `disconnect`

```sh
synscan-controller connect
# Connected: tcp://192.168.4.1:4030
# Protocol:  v4 (auto-detected)
# Mount version: 4.37.7
# Site pushed: lat 55.6761, lon 12.5683, timezone Europe/Copenhagen (UTC+01:00)
# Local time pushed: 2025-11-28 16:00:00 (UTC+01:00)

synscan-controller disconnect   # close the link (in a standalone invocation: "Not connected.", exit 1)
```

`connect` opens the link (TCP first, UDP fallback when
`transport = "auto"`), auto-detects the protocol dialect from the `:V#`
reply (unless forced via `protocol` in the config), then pushes the
configured site (longitude, latitude, timezone) and local date/time to the
mount — on **every** connect, so a freshly (re)connected mount always runs
with our clock and location — and prints the firmware version.
`disconnect` closes the session link; in a one-shot CLI invocation there is
no open session, so it prints `Not connected.` and exits 1.

### `status`

```sh
synscan-controller status
# Link:      tcp://192.168.4.1:4030
# Protocol:  v4
# RA:        12:30:00 (12.5000 h)
# Dec:       +45*30'00 (+45.5000 deg)
# Tracking:  equatorial (mode 2), 15.041 arcsec/s (60 quarter-arcsec/s)
# Parked:    no (client-tracked; no parked-state query in the v3/v4 protocol)
# Alignment: 2-star aligned
# Slewing:   no
```

On the v3 dialect the tracking-rate line reads
`n/a (v3 protocol has no tracking-rate query)`, and alignment is only
`aligned`/`not aligned` (v3 firmware reports 0/1, not the star count).

### `goto RA DEC`

```sh
synscan-controller goto 12.5 45.5     # RA 12.5 h, Dec +45.5 deg; waits for arrival
```

RA in decimal hours (0..24), Dec in decimal degrees (-90..+90). Both are
validated **before** anything is sent (invalid input exits 2 without
touching the mount). The goto sequence is dialect-specific — v3 sends the
precise `:rXXXXXXXX,XXXXXXXX#`; v4 stages `:SrHH:MM:SS#` + `:Sd±DD*MM'SS#`
then `:MS#` — and the command then polls the slewing query (`:L#`) until
the mount reports arrival (default timeout 300 s), printing the final
position.

### `align N`

```sh
synscan-controller align 2    # 2-star alignment (N = 1, 2 or 3)
```

Walks you through an N-star alignment: picks N bright catalog stars that are
up right now at the configured site (sidereal-time/altitude estimate,
altitude ≥ 20°, ≥ 2 h RA separation when the sky allows), slews to each one,
waits for arrival, then prompts you to center the star in the
eyepiece/camera and press Enter — the mount is then synced on it (v3:
`:sXXXXXXXX,XXXXXXXX#`; v4: `:Sr…#` + `:Sd…#` + `:CM#`). Answer `q` (or
EOF/Ctrl-C) at a prompt to abort; the abort reports how many stars were
synced and exits 1.

### `nudge DIR [SECONDS] [--rate ARCSEC/S]`

```sh
synscan-controller nudge N            # slew north at ~sidereal rate until 'stop' (or a goto/another nudge)
synscan-controller nudge E 2 --rate 150   # hold an east slew at 150 arcsec/s for 2 s, then auto-stop
```

Directional slew for centering: `N`, `S`, `E` or `W` (case-insensitive), via
the `:P` motor-passthrough command with a variable rate (both dialects use
the same bytes). Default rate 15.041 arcsec/s (~1x sidereal; protocol max
16383.75 arcsec/s). With `SECONDS` the slew is held that long and then
stopped automatically ("pulse"); without it, the slew runs until `stop`, a
`goto`, or another nudge. Direction, rate and seconds are validated before
anything is sent.

### `stop`

```sh
synscan-controller stop
```

Immediately halts all motion: `:M#` (Cancel GOTO / abort) plus a rate-0 `:P`
on each motor axis, in both dialects. Aborts any in-progress slew or goto.

### `track on|off` / `track rate NAME`

```sh
synscan-controller track off          # disable tracking (:T chr(0)#)
synscan-controller track on           # re-assert current mode (equatorial if off)
synscan-controller track rate lunar   # named rate: sidereal | lunar | solar (v4 only: :GTxxxxxx#)
```

Tracking mode is `:T chr(mode)#` in both dialects (0=off, 1=alt-az,
2=equatorial, 3=PEC). `track rate` sets sidereal (15.041″/s),
lunar (14.685″/s) or solar (15″/s), encoded as quarter-arcsec/s; the **v3
protocol has no tracking-rate command**, so on v3 it is a clear error
(nothing is sent, exit 2) and `status` shows `n/a` for the rate.

### `park` / `unpark`

```sh
synscan-controller park      # stop tracking + slew to home (Az 0, Alt 90), wait for arrival
synscan-controller unpark    # re-enable tracking at the current mode (equatorial if off)
```

Neither protocol dialect has a park command, so `park` follows INDI's
legacy `Park()`: `:T chr(0)#` then the Az/Alt home goto
`:b00000000,40000000#`, waiting for arrival. The parked state is tracked
client-side (no parked-state query exists in either dialect), which `status`
reports as `yes`/`no`/`unknown`.

### `raw CMD`

```sh
synscan-controller raw ':GR#'    # delimiters optional: raw GR also works
```

Sends a raw SynScan command body (`:`/`#` delimiters optional) verbatim and
prints the reply payload. A mount error reply (`!code#`) is printed with a
decoded description and exits 1; a malformed command exits 2.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | link/protocol error (unreachable, timeout, malformed reply), mount error reply on `raw`, `disconnect` with no open session, `align` aborted at a prompt, `discover` found no endpoint |
| `2` | usage or config error — invalid arguments (bad coordinates, direction, rate, seconds, subnet, ...) or an invalid config file; argument validation happens **before** anything is sent to the mount |
| `130` | interrupted with Ctrl-C |

## Configuration

Configuration lives at `~/.config/synscan-controller/config.toml` (honours
`$XDG_CONFIG_HOME`). If the file does not exist yet, the first command
creates it with defaults. Override the path with `--config PATH` (global
option, wins first) or the `SYNSCAN_CONTROLLER_CONFIG` environment variable:

```toml
# synscan-controller configuration
host = "192.168.4.1"     # SynScan WiFi adapter address (AP default: 192.168.4.1)
port = 4030              # TCP (primary)
udp_port = 11880         # UDP (fallback)
transport = "auto"       # "tcp" | "udp" | "auto" (tcp first, udp fallback)
protocol = "auto"        # "auto" | "v3" | "v4" SynScan dialect (auto = detect via :V#)
timeout = 5.0            # seconds to wait for a '#'-terminated reply

[site]
latitude = 55.6761
longitude = 12.5683
timezone = "Europe/Copenhagen"
```

The `[site]` table (latitude/longitude in degrees, IANA timezone) is pushed
to the mount on every connect together with the local date/time.

## Protocol notes: two SynScan dialects, auto-detected

Sky-Watcher mounts speak one of **two** serial protocol dialects depending
on firmware generation; over the WiFi adapter the client cannot know in
advance which one it will meet:

- **v3 "hex"** (SSAP-F-160414V1-EN, SynScan Serial Communication Protocol
  3.3): bare `#`-terminated replies (`042507#`), hex angles, binary `:W`/`:H`
  site/time setters, precise goto/sync `:r…#`/`:s…#`. **No tracking-rate
  query exists.**
- **v4 "ASCII"** (SynScan App Protocol): `=`-prefixed replies
  (`=12:34:56#`), ASCII angles and setters, goto `:Sr…#` + `:Sd…#` + `:MS#`,
  sync `:CM#`, tracking-rate query/set `:GT#`/`:GTxxxxxx#`.

Both frame commands as `:body#` and use `!code#` error replies. At
`connect()`, `protocol = "auto"` (the default) sends `:V#` and sniffs the
reply shape — `=`-prefixed ⇒ v4, bare hex ⇒ v3 — then uses the matching
command set for everything else; `protocol = "v3"`/`"v4"` forces a dialect
and skips the detection round-trip. Full details, including the
dialect-specific longitude-sign traps, are in
[`docs/adr/0001-protocol-dialect-autodetect.md`](docs/adr/0001-protocol-dialect-autodetect.md);
non-obvious command choices are logged in
[`docs/wiki/decisions.md`](docs/wiki/decisions.md).

## Testing

```sh
uv run pytest -q -n auto                 # full test suite (pytest-xdist), headless
uv run pytest -q -n auto -m "not slow"   # fast loop: deselects the live-hardware test
uv run pytest -q                         # single-process
uv tool run ruff check                   # lint
uv tool run ty check                     # typecheck
```

The suite is fully headless: the link layer is tested against
`link/mock_mount.py`, a scriptable in-process `MockMount` that emulates both
firmware dialects, so no test touches real hardware by default.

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

## Development

Managed with [uv](https://docs.astral.sh/uv/). Requires Python 3.14 (uv
auto-installs it per `requires-python`; `.python-version` pins 3.14).

```sh
uv sync                          # create .venv + install dev deps
uv run pytest -q -n auto         # run the test suite (pytest-xdist)
uv run synscan-controller --help # CLI smoke check
uv tool run ruff check           # lint
uv tool run ty check             # typecheck
```

CI (`.github/workflows/ci.yml`) runs `uv sync --locked`,
`uv run pytest -q -n auto`, `uv tool run ruff check` and
`uv tool run ty check` on every push and PR.

Layout: src layout — `src/synscan_controller/` with `cli.py` (commands),
`config.py` (TOML config), `discover.py` (LAN scan), `align.py` (bright-star
catalog + sidereal-time selection), and `link/` (transports, the v3/v4
protocol codec, the mount client, errors, and the `MockMount` test double);
tests in `tests/`.

### Repo docs

- `AGENTS.md` — pointers for coding agents (issue tracker, triage labels,
  domain docs).
- `docs/agents/` — how agents use the tracker (`issue-tracker.md`), the
  triage-label vocabulary (`triage-labels.md`) and the domain docs
  (`domain.md`).
- `docs/adr/` — architecture decision records
  (`0001-protocol-dialect-autodetect.md`).
- `docs/wiki/` — short decision log (`decisions.md`).

Bugs, features and work items are tracked as
[GitHub issues](https://github.com/DanielAndreasen/synscan-controller/issues).
