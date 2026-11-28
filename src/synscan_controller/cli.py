"""Command-line entry point for synscan-controller.

Also runnable as ``uv run python -m synscan_controller``.

Commands::

    synscan-controller connect      # open link, push site/time, show version
    synscan-controller disconnect   # close the link
    synscan-controller status       # RA/Dec, tracking, alignment, slewing
    synscan-controller goto 12.5 45.5  # slew to RA 12.5 h, Dec +45.5 deg
    synscan-controller align 2      # 2-star alignment: slew to each star, user
                                    # centers it and confirms, then sync
    synscan-controller nudge N [2]  # directional slew (N/S/E/W) for centering,
                                    # optionally held for N seconds then stopped;
                                    # --rate sets the speed in arcsec/s
    synscan-controller stop         # immediately halt all motion (aborts any
                                    # slew/goto)
    synscan-controller track on|off # enable/disable tracking (:T chr(mode)#)
    synscan-controller track rate sidereal|lunar|solar
                                    # set a named tracking rate (v4 only: :GTxxxxxx#;
                                    # the v3 protocol has no tracking-rate command)
    synscan-controller park         # stop tracking + slew to home (Az 0, Alt 90),
                                    # wait for arrival (INDI legacy Park vector)
    synscan-controller unpark       # re-enable tracking at the current mode
    synscan-controller discover [--subnet CIDR]... [--timeout S] [--workers N]
                                    # scan the LAN for a SynScan endpoint (TCP 4030 /
                                    # TCP 11882 / UDP 11880, probe ':V#'); --save writes
                                    # the found host/port/transport to the config file
    synscan-controller raw ':GR#'   # raw SynScan command passthrough

``main(argv, mount_factory=...)`` accepts a factory building a
:class:`~synscan_controller.link.client.MountClient` from the config —
tests inject a :class:`~synscan_controller.link.mock_mount.MockMount`.
``discover`` additionally accepts ``prober=`` / ``subnets=`` so tests can
fake the LAN scan without any real network I/O.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from . import align as align_catalog
from .config import (
    Config,
    ConfigError,
    load_config,
    resolve_config_path,
    save_config,
)
from .discover import (
    DEFAULT_SCAN_TIMEOUT,
    DEFAULT_SCAN_WORKERS,
    PROBE_PORTS,
    LinkProber,
    Prober,
    expand_subnet,
    local_subnets,
    scan,
)
from .link import (
    LinkError,
    MountClient,
    MountStatus,
    ProtocolError,
    build_client,
    codec,
)
from .link.client import DEFAULT_NUDGE_RATE_ARCSEC_PER_SEC

MountFactory = Callable[[Config], MountClient]

#: Client kept open between commands within one process (used by tests and
#: by ``connect`` -> ``disconnect`` in the same invocation chain).
_session: MountClient | None = None


def reset_session() -> None:
    """Drop the process-local session client (used by tests)."""
    global _session
    if _session is not None:
        try:
            _session.disconnect()
        except LinkError:
            pass
        _session = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="synscan-controller",
        description=(
            "Controller for Sky-Watcher SynScan mounts over the SynScan "
            "WiFi adapter."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="config file path (default: ~/.config/synscan-controller/config.toml)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("connect", help="open the link and push site/time to the mount")
    sub.add_parser("disconnect", help="close the link to the mount")
    sub.add_parser(
        "status", help="show RA/Dec, tracking state+rate, parked state, alignment, slewing"
    )
    raw = sub.add_parser("raw", help="send a raw SynScan command, e.g. raw ':GR#'")
    raw.add_argument("command", help="raw command, with or without ':'/'#' delimiters")
    goto = sub.add_parser(
        "goto",
        help="slew to equatorial coordinates: RA in hours, Dec in degrees",
    )
    goto.add_argument("ra", help="right ascension in decimal hours (0..24, e.g. 12.5)")
    goto.add_argument(
        "dec", help="declination in decimal degrees (-90..+90, e.g. +45.5)"
    )
    align_cmd = sub.add_parser(
        "align",
        help="1/2/3-star alignment: slew to each alignment star, center it in the "
        "eyepiece/camera, confirm in the CLI, then sync the mount on it",
    )
    align_cmd.add_argument(
        "stars", type=int, choices=(1, 2, 3), help="number of alignment stars (1, 2 or 3)"
    )
    nudge = sub.add_parser(
        "nudge",
        help="directional slew (nudge) for centering: N, S, E or W at a settable "
        "rate; with SECONDS the slew is held that long, then stopped automatically",
    )
    nudge.add_argument("direction", help="nudge direction: N, S, E or W (case-insensitive)")
    nudge.add_argument(
        "seconds",
        nargs="?",
        type=float,
        default=None,
        help="hold the slew for this many seconds, then stop automatically "
        "(default: slew until 'stop', a goto, or another nudge)",
    )
    nudge.add_argument(
        "--rate",
        type=float,
        default=DEFAULT_NUDGE_RATE_ARCSEC_PER_SEC,
        metavar="ARCSEC/S",
        help=f"slew rate in arcsec/s (default: {DEFAULT_NUDGE_RATE_ARCSEC_PER_SEC}, "
        "~1x sidereal; protocol max 16383.75)",
    )
    sub.add_parser("stop", help="immediately halt all motion (aborts any in-progress slew/goto)")
    track = sub.add_parser(
        "track",
        help="tracking control: 'on'/'off', or set a named rate "
        "('track rate sidereal|lunar|solar'; v4 only)",
    )
    track_sub = track.add_subparsers(dest="track_cmd", required=True)
    track_sub.add_parser(
        "on", help="enable tracking (re-asserts the current mode; equatorial if off)"
    )
    track_sub.add_parser("off", help="disable tracking (:T chr(0)#)")
    track_rate = track_sub.add_parser(
        "rate", help="set a named tracking rate (v4 only: :GTxxxxxx#)"
    )
    track_rate.add_argument("rate", help="tracking rate: sidereal, lunar or solar")
    sub.add_parser(
        "park",
        help="park the mount: stop tracking and slew to the home position "
        "(Az 0, Alt 90), waiting for arrival",
    )
    sub.add_parser(
        "unpark", help="unpark: re-enable tracking at the current mode (equatorial if off)"
    )
    discover = sub.add_parser(
        "discover",
        help="scan the LAN for a SynScan endpoint: probe each host on TCP 4030, "
        "TCP 11882 (station mode) and UDP 11880 with ':V#'; --save writes the found "
        "host/port/transport to the config file so later commands use it",
    )
    discover.add_argument(
        "--subnet",
        action="append",
        default=None,
        metavar="CIDR",
        help="subnet to scan, e.g. 192.168.1.0/24 (repeatable; default: the subnets "
        "of this machine's own network interfaces)",
    )
    discover.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_SCAN_TIMEOUT,
        metavar="SECONDS",
        help=f"per-probe timeout in seconds (default: {DEFAULT_SCAN_TIMEOUT:g})",
    )
    discover.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_SCAN_WORKERS,
        metavar="N",
        help=f"parallel probe workers (default: {DEFAULT_SCAN_WORKERS})",
    )
    discover.add_argument(
        "--save",
        action="store_true",
        help="write the discovered host/port/transport to the config file "
        "(~/.config/synscan-controller/config.toml) so later commands use it",
    )
    return parser


def normalize_raw_command(text: str) -> str:
    """Strip optional ``:``/``#`` delimiters from a raw CLI command."""
    body = text.strip()
    if body.startswith(codec.CMD_PREFIX):
        body = body[1:]
    if body.endswith(codec.REPLY_TERMINATOR):
        body = body[:-1]
    if not body:
        raise ProtocolError("empty raw command")
    return body


def _ensure_client(config: Config, factory: MountFactory) -> tuple[MountClient, bool]:
    """Return (client, owned): reuse the session client, else connect a new one."""
    global _session
    if _session is not None and _session.is_connected:
        return _session, False
    client = factory(config)
    client.connect()
    return client, True


def _cmd_connect(config: Config, factory: MountFactory) -> int:
    global _session
    if _session is not None and _session.is_connected:
        print(f"Already connected: {_session.link_description()}")
        return 0
    client = factory(config)
    client.connect()  # detects dialect, pushes site coordinates + local time
    _session = client
    site = config.site
    detected = "auto-detected" if config.protocol == "auto" else "forced by config"
    print(f"Connected: {client.link_description()}")
    print(f"Protocol:  {client.dialect_name} ({detected})")
    print(f"Mount version: {client.get_version()}")
    if client.site is not None:
        offset = site.utc_offset(client.now())
        total = int(offset.total_seconds()) // 60
        sign = "+" if total >= 0 else "-"
        hours, minutes = divmod(abs(total), 60)
        tz = f"UTC{sign}{hours:02d}:{minutes:02d}"
        print(
            f"Site pushed: lat {site.latitude}, lon {site.longitude}, "
            f"timezone {site.timezone} ({tz})"
        )
        local = site.local_time(client.now())
        print(f"Local time pushed: {local:%Y-%m-%d %H:%M:%S} ({tz})")
    return 0


def _cmd_disconnect() -> int:
    global _session
    if _session is not None and _session.is_connected:
        description = _session.link_description()
        _session.disconnect()
        _session = None
        print(f"Disconnected: {description}")
        return 0
    print("Not connected.")
    return 1


def _tracking_line(status: MountStatus) -> str:
    """The ``Tracking:  …`` status line (mode + rate) for a MountStatus."""
    if status.tracking_rate_qas is None:
        rate = "n/a (v3 protocol has no tracking-rate query)"
    else:
        rate = (
            f"{status.tracking_rate_arcsec_per_sec:.3f} arcsec/s "
            f"({status.tracking_rate_qas} quarter-arcsec/s)"
        )
    return f"Tracking:  {status.tracking_mode_name} (mode {status.tracking_mode}), {rate}"


def _parked_line(status: MountStatus) -> str:
    """The ``Parked:    …`` status line.

    Neither the v3 nor the v4 protocol has a parked-state query, so the
    state is tracked client-side; report that clearly (None = unknown).
    """
    if status.parked is None:
        return (
            "Parked:    unknown (no parked-state query in the v3/v4 protocol; "
            "not parked/unparked this session)"
        )
    state = "yes" if status.parked else "no"
    return f"Parked:    {state} (client-tracked; no parked-state query in the v3/v4 protocol)"


def _cmd_status(config: Config, factory: MountFactory) -> int:
    client, owned = _ensure_client(config, factory)
    try:
        status = client.get_status()
        ra = codec.format_hms(status.ra_hours)
        dec = codec.format_dms(status.dec_deg)
        print(f"Link:      {client.link_description()}")
        print(f"Protocol:  {client.dialect_name}")
        print(f"RA:        {ra} ({status.ra_hours:.4f} h)")
        print(f"Dec:       {dec} ({status.dec_deg:.4f} deg)")
        print(_tracking_line(status))
        print(_parked_line(status))
        alignment = (
            f"{status.alignment_stars}-star aligned"
            if status.aligned
            else "not aligned"
        )
        print(f"Alignment: {alignment}")
        print(f"Slewing:   {'yes' if status.slewing else 'no'}")
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_raw(config: Config, factory: MountFactory, text: str) -> int:
    try:
        body = normalize_raw_command(text)
    except ProtocolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    client, owned = _ensure_client(config, factory)
    try:
        try:
            reply = client.send_raw(body)
        except ProtocolError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    finally:
        if owned:
            client.disconnect()
    print(reply.raw.decode("ascii"))
    if not reply.ok:
        code = reply.error_code
        print(
            f"mount error !{code:X}: {codec.describe_error(code)}",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_goto(
    config: Config,
    factory: MountFactory,
    ra_text: str,
    dec_text: str,
    *,
    poll_interval: float,
    timeout: float,
) -> int:
    # Validate BEFORE connecting: invalid coordinates must not send anything.
    try:
        ra = float(ra_text)
    except ValueError:
        print(
            f"error: invalid RA {ra_text!r}: not a number (RA is decimal hours, e.g. 12.5)",
            file=sys.stderr,
        )
        return 2
    try:
        dec = float(dec_text)
    except ValueError:
        print(
            f"error: invalid Dec {dec_text!r}: not a number (Dec is decimal degrees, e.g. +45.5)",
            file=sys.stderr,
        )
        return 2
    try:
        codec.validate_ra_dec(ra, dec)
    except ProtocolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    client, owned = _ensure_client(config, factory)
    try:
        client.goto(ra, dec)  # dialect-specific goto sequence (v3 :r…#, v4 :Sr/:Sd/:MS#)
        print(
            f"Slewing to RA {codec.format_hms(ra % 24)} ({ra:.4f} h), "
            f"Dec {codec.format_dms(dec)} ({dec:.4f} deg)"
        )
        status = client.wait_for_arrival(poll_interval=poll_interval, timeout=timeout)
        print(
            f"Arrived:   RA {codec.format_hms(status.ra_hours)} ({status.ra_hours:.4f} h), "
            f"Dec {codec.format_dms(status.dec_deg)} ({status.dec_deg:.4f} deg)"
        )
        print(f"Slewing:   {'yes' if status.slewing else 'no'}")
        return 0
    finally:
        if owned:
            client.disconnect()


def _alignment_state_text(stars: int) -> str:
    return f"{stars}-star aligned" if stars > 0 else "not aligned"


def _cmd_align(
    config: Config,
    factory: MountFactory,
    count: int,
    *,
    poll_interval: float,
    timeout: float,
    input_fn: Callable[[str], str],
) -> int:
    """Walk the user through a 1/2/3-star alignment.

    For each chosen star: slew (goto + wait_for_arrival), prompt the user to
    center the star and confirm, then send the sync command of the detected
    dialect.  ``q``/EOF at a prompt aborts; Ctrl-C propagates to ``main``.
    """
    client, owned = _ensure_client(config, factory)
    try:
        site = config.site
        try:
            stars = align_catalog.select_alignment_stars(
                count,
                now_utc=client.now(),
                latitude=site.latitude,
                longitude_east=site.longitude,
            )
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"Starting {count}-star alignment ({client.dialect_name} protocol).")
        done = 0
        for i, star in enumerate(stars, start=1):
            print(
                f"[{i}/{count}] Slewing to {star.name}: "
                f"RA {codec.format_hms(star.ra_hours % 24)} ({star.ra_hours:.4f} h), "
                f"Dec {codec.format_dms(star.dec_deg)} ({star.dec_deg:.4f} deg)"
            )
            client.goto(star.ra_hours, star.dec_deg)
            status = client.wait_for_arrival(poll_interval=poll_interval, timeout=timeout)
            print(
                f"[{i}/{count}] Arrived at {star.name}: "
                f"RA {codec.format_hms(status.ra_hours)} ({status.ra_hours:.4f} h), "
                f"Dec {codec.format_dms(status.dec_deg)} ({status.dec_deg:.4f} deg), "
                f"slewing: {'yes' if status.slewing else 'no'}"
            )
            try:
                answer = input_fn(
                    f"[{i}/{count}] Center {star.name} in the eyepiece/camera, then "
                    "press Enter to sync ('q' + Enter to abort): "
                )
            except EOFError:
                answer = "q"  # no stdin (non-interactive): abort like 'q'
            if answer.strip().lower() in ("q", "quit", "abort"):
                state = _alignment_state_text(client.get_alignment_stars())
                print(
                    f"Alignment aborted after {done} of {count} star(s) synced; "
                    f"mount reports: {state}."
                )
                return 1
            client.sync(star.ra_hours, star.dec_deg)  # dialect-specific sync command
            done += 1
            print(f"[{i}/{count}] Synced on {star.name}.")
        status = client.get_status()
        note = ""
        if client.dialect_name == "v3" and count > 1:
            note = " (v3 firmware only reports aligned/not-aligned)"
        print(
            f"Alignment complete: mount reports "
            f"{_alignment_state_text(status.alignment_stars)}{note}."
        )
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_nudge(
    config: Config,
    factory: MountFactory,
    direction_text: str,
    seconds: float | None,
    rate: float,
    *,
    sleep_fn: Callable[[float], None],
) -> int:
    # Validate BEFORE connecting: invalid arguments must not send anything.
    try:
        direction = codec.coerce_slew_direction(direction_text)
    except ProtocolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if seconds is not None and (not math.isfinite(seconds) or seconds <= 0):
        print(
            f"error: invalid seconds {seconds!r}: must be a positive finite number",
            file=sys.stderr,
        )
        return 2
    try:
        codec.validate_slew_rate(rate)
    except ProtocolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    client, owned = _ensure_client(config, factory)
    try:
        hold = f" for {seconds:g} s" if seconds is not None else " (until 'stop')"
        print(
            f"Nudging {direction.value} at {rate:.3f} arcsec/s "
            f"({client.dialect_name} protocol){hold}..."
        )
        client.nudge(direction, rate_arcsec_per_sec=rate, seconds=seconds, sleep=sleep_fn)
        if seconds is not None:
            print(f"Stopped after {seconds:g} s.")
        print(f"Slewing:   {'yes' if client.is_slewing() else 'no'}")
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_stop(config: Config, factory: MountFactory) -> int:
    client, owned = _ensure_client(config, factory)
    try:
        client.stop()  # :M# abort + rate-0 :P on both axes, in the detected dialect
        print("Stopped: aborted any slew/goto and halted both axes.")
        print(f"Slewing:   {'yes' if client.is_slewing() else 'no'}")
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_track(
    config: Config,
    factory: MountFactory,
    action: str,
    rate_name: str | None,
) -> int:
    # Validate the rate name BEFORE connecting: bad args must not send anything.
    if action == "rate":
        try:
            codec.tracking_rate_qas(rate_name or "")
        except ProtocolError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    client, owned = _ensure_client(config, factory)
    try:
        if action == "on":
            mode = client.track_on()  # :t# query, then :T chr(mode)#
            print(f"Tracking on: mode {mode}.")
        elif action == "off":
            client.track_off()  # :T chr(0)#
            print("Tracking off.")
        else:
            try:
                qas = client.set_tracking_rate(rate_name or "")
            except ProtocolError as e:
                # e.g. v3 firmware: the protocol has no tracking-rate command
                print(f"error: {e}", file=sys.stderr)
                return 2
            name = (rate_name or "").strip().lower()
            arcsec = codec.TRACKING_RATES_ARCSEC_PER_SEC[name]
            print(
                f"Tracking rate set: {name} = {arcsec} arcsec/s -> "
                f"{qas} quarter-arcsec/s ({qas / 4:.3f} arcsec/s on the wire)."
            )
        print(_tracking_line(client.get_status()))
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_park(
    config: Config,
    factory: MountFactory,
    *,
    poll_interval: float,
    timeout: float,
) -> int:
    client, owned = _ensure_client(config, factory)
    try:
        # :T chr(0)# + :b00000000,40000000# (INDI legacy Park vector), then
        # wait for arrival; parked state is client-tracked (no query exists)
        status = client.park(poll_interval=poll_interval, timeout=timeout)
        print("Parking: stopped tracking and slewed to home (Az 0 deg, Alt 90 deg); arrived.")
        print(_parked_line(status))
        print(_tracking_line(status))
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_unpark(config: Config, factory: MountFactory) -> int:
    client, owned = _ensure_client(config, factory)
    try:
        mode = client.unpark()  # :t# query, then :T chr(mode)#
        print(f"Unparked: tracking re-enabled (mode {mode}).")
        print(_tracking_line(client.get_status()))
        return 0
    finally:
        if owned:
            client.disconnect()


def _cmd_discover(
    config_path: Path | None,
    cfg: Config,
    *,
    subnet_args: Sequence[str] | None,
    timeout: float,
    workers: int,
    save: bool,
    prober: Prober | None,
    subnets: Sequence[str] | None,
) -> int:
    """Scan the LAN for a SynScan endpoint; optionally persist it to the config.

    ``subnet_args`` (--subnet) wins over the injected ``subnets`` (tests),
    which win over auto-detection from the local interfaces.  ``prober``
    defaults to the real :class:`~.discover.LinkProber`; tests inject a fake.
    """
    # Validate BEFORE probing: bad arguments must not scan anything.
    if not math.isfinite(timeout) or timeout <= 0:
        print(
            f"error: invalid --timeout {timeout!r}: must be a positive finite number",
            file=sys.stderr,
        )
        return 2
    if workers < 1:
        print(f"error: invalid --workers {workers}: must be >= 1", file=sys.stderr)
        return 2
    if subnet_args:
        selected = list(subnet_args)
    elif subnets is not None:
        selected = list(subnets)
    else:
        selected = local_subnets()
    if not selected:
        print(
            "error: no subnets to scan (none detected on the local interfaces); "
            "pass --subnet CIDR, e.g. --subnet 192.168.1.0/24",
            file=sys.stderr,
        )
        return 2
    try:
        hosts: list[str] = []
        for subnet in selected:
            hosts.extend(expand_subnet(subnet))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    active_prober: Prober = prober if prober is not None else LinkProber()
    ports_desc = ", ".join(f"{label}:{port}" for label, port in PROBE_PORTS)
    print(
        f"Scanning {len(hosts)} host(s) on {', '.join(selected)} "
        f"({ports_desc}, timeout {timeout:g}s, {workers} workers)..."
    )
    found = scan(hosts, active_prober, timeout=timeout, workers=workers)
    if not found:
        print("No SynScan endpoint found.")
        return 1
    for d in found:
        print(
            f"Found SynScan mount: {d.host}:{d.port} ({d.transport}), "
            f"dialect {d.dialect}, firmware version {d.version}"
        )
    if save:
        best = found[0]  # scan order: by host, tcp before udp
        if best.transport == "udp":
            updated = replace(cfg, host=best.host, udp_port=best.port, transport="udp")
        else:
            updated = replace(cfg, host=best.host, port=best.port, transport="tcp")
        path = save_config(updated, resolve_config_path(config_path))
        print(
            f"Saved to {path}: host = {updated.host}, port = {updated.port}, "
            f"udp_port = {updated.udp_port}, transport = {updated.transport} "
            "(later commands will use this endpoint)"
        )
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    mount_factory: MountFactory | None = None,
    config: Config | None = None,
    slew_poll_interval: float = 1.0,
    slew_timeout: float = 300.0,
    input_fn: Callable[[str], str] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    prober: Prober | None = None,
    subnets: Sequence[str] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    factory: MountFactory = mount_factory or build_client
    try:
        cfg = config if config is not None else load_config(args.config)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    try:
        if args.cmd == "connect":
            return _cmd_connect(cfg, factory)
        if args.cmd == "disconnect":
            return _cmd_disconnect()
        if args.cmd == "status":
            return _cmd_status(cfg, factory)
        if args.cmd == "raw":
            return _cmd_raw(cfg, factory, args.command)
        if args.cmd == "goto":
            return _cmd_goto(
                cfg,
                factory,
                args.ra,
                args.dec,
                poll_interval=slew_poll_interval,
                timeout=slew_timeout,
            )
        if args.cmd == "align":
            return _cmd_align(
                cfg,
                factory,
                args.stars,
                poll_interval=slew_poll_interval,
                timeout=slew_timeout,
                input_fn=input_fn if input_fn is not None else input,
            )
        if args.cmd == "nudge":
            return _cmd_nudge(
                cfg,
                factory,
                args.direction,
                args.seconds,
                args.rate,
                sleep_fn=sleep_fn if sleep_fn is not None else time.sleep,
            )
        if args.cmd == "stop":
            return _cmd_stop(cfg, factory)
        if args.cmd == "track":
            return _cmd_track(cfg, factory, args.track_cmd, getattr(args, "rate", None))
        if args.cmd == "park":
            return _cmd_park(
                cfg, factory, poll_interval=slew_poll_interval, timeout=slew_timeout
            )
        if args.cmd == "unpark":
            return _cmd_unpark(cfg, factory)
        if args.cmd == "discover":
            return _cmd_discover(
                args.config,
                cfg,
                subnet_args=args.subnet,
                timeout=args.timeout,
                workers=args.workers,
                save=args.save,
                prober=prober,
                subnets=subnets,
            )
    except LinkError as e:
        print(f"link error: {e}", file=sys.stderr)
        return 1
    except ProtocolError as e:
        print(f"protocol error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # e.g. Ctrl-C at an align prompt: abort cleanly with a clear state
        print("aborted by user (Ctrl-C)", file=sys.stderr)
        return 130
    parser = build_parser()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
