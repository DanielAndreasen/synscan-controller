"""MockMount: a scriptable in-process test double for a SynScan mount.

Implements the same :class:`~.client.MountClient` interface as the real
:class:`~.client.SynScanClient`, so tests (unit and CLI/capsys) exercise
the real client logic against it — including the connect-time dialect
autodetection.  The emulated mount speaks one firmware dialect, selected
with ``firmware="v3"`` (hex dialect, bare replies + binary ``W``/``H``)
or ``firmware="v4"`` (ASCII dialect, ``=``-prefixed replies).

The mock

* records every command as raw wire bytes (:attr:`sent`) and as a body
  bytes object (:attr:`commands`), and every reply it produced
  (:attr:`replies`);
* answers the standard command set of its firmware dialect from its
  mutable state (``ra_hours``, ``dec_deg``, ``tracking_rate_qas``,
  ``tracking_mode``, ``alignment_stars``, ``slewing``, ``version``);
* emulates sync: the sync command of its dialect (v3 ``:sXXXXXXXX,XXXXXXXX#``,
  v4 ``:CM#`` after staging with ``:Sr…#``/``:Sd…#``) records the synced
  position in :attr:`syncs` and adds one alignment star (capped at 3), so
  the alignment query (``:J#``/``:j#``) reflects the syncs;
* emulates goto: the goto command of its dialect (v3 ``:rXXXXXXXX,XXXXXXXX#``,
  v4 ``:Sr…#`` + ``:Sd…#`` + ``:MS#``) starts a slew (``slewing=True``), and
  arrival is reported by the slewing query (``:L#``) only after
  ``slew_polls`` polls, at which point the position snaps to the target;
* emulates nudge/stop: the ``:P`` motor passthrough (8-byte body; mode 2 =
  fixed rate index in byte 4, mode 3 = variable quarter-arcsec/s 16-bit BE
  in bytes 4..5; rate 0 = stop that axis) starts/stops a *manual* slew on
  one axis — unlike a goto, a manual nudge never auto-arrives (``:L#``
  keeps answering "1") until a rate-0 ``:P`` or ``:M`` stops it — and
  ``:M#`` aborts any slew (goto or nudge).  Every rate>0 ``:P`` is decoded
  into :attr:`nudges` as ``(direction_letter, mode, rate)``.  Acks follow
  the firmware framing (bare ``#`` in v3, ``=#`` in v4);
* emulates tracking and parking: ``:T chr(mode)#`` (set tracking mode, both
  dialects; in v4 distinguished from the ``:T±hh#`` timezone setter by the
  raw mode byte) updates :attr:`tracking_mode`, and re-enabling tracking
  (mode > 0) clears the parked flag (INDI UnPark = SetTrackEnabled).  The
  Az/Alt goto ``:bXXXXXXXX,XXXXXXXX#`` starts a goto slew like ``:r…#``/
  ``:MS#``; when its target is the park position (Az 0°, Alt 90° =
  ``b00000000,40000000``, INDI legacy Park()), the mock reports parked once
  the slew arrives.  In v4, ``:GTxxxxxx#`` sets :attr:`tracking_rate_qas`
  (``:GT#`` with a payload; the v3 protocol has no rate command and errors).
  Parked state lives in :attr:`parked` (None = unknown, since no dialect
  has a parked-state query);
* records the site/time pushed by ``connect()`` in :attr:`site_state`;
* is scriptable: ``script={b"GR": "=12:34:56#"}`` overrides a reply — the
  value may be a full raw reply (``=...#`` / ``!...#``), a bare payload
  (framed per the mock's firmware), or a callable ``(command) -> str``;
* can simulate an unreachable mount with ``fail_open=LinkUnreachable(...)``.

Example::

    mount = MockMount(site=cfg.site, firmware="v4", script={b"L": "1"})
    mount.connect()                      # detects dialect, pushes site + time
    assert mount.send("GR") == "12:34:56"
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from ..config import SiteConfig
from . import codec
from .client import MountClient
from .codec import Dialect
from .errors import LinkError, LinkTimeout, NotConnectedError

ScriptValue = str | bytes | Callable[[bytes], str]


def _ok(payload: str) -> bytes:
    return f"{codec.OK_PREFIX}{payload}{codec.REPLY_TERMINATOR}".encode("ascii")


def _bare(payload: str | bytes) -> bytes:
    """v3-style success reply: bare payload + '#', no '=' prefix."""
    raw = payload.encode("latin-1") if isinstance(payload, str) else payload
    return raw + codec.REPLY_TERMINATOR.encode("ascii")


def _error(code: int) -> bytes:
    return f"{codec.ERROR_PREFIX}{code:X}{codec.REPLY_TERMINATOR}".encode("ascii")


def _normalize_reply(value: ScriptValue, command: bytes, dialect: Dialect) -> bytes:
    resolved: str | bytes
    if isinstance(value, Callable):  # collections.abc.Callable, for narrowing
        resolved = value(command)
    else:
        resolved = value
    if isinstance(resolved, bytes):
        raw = resolved
    else:
        text = resolved
        if text.startswith((codec.OK_PREFIX, codec.ERROR_PREFIX)):
            raw = text.encode("ascii")
        elif dialect is Dialect.V3:
            raw = _bare(text)
        else:
            raw = _ok(text)
    if not raw.endswith(codec.REPLY_TERMINATOR.encode("ascii")):
        raw += codec.REPLY_TERMINATOR.encode("ascii")
    return raw


class MockMount(MountClient):
    """Scriptable fake mount speaking one SynScan firmware dialect."""

    def __init__(
        self,
        *,
        site: SiteConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        protocol: str = "auto",
        firmware: str = "v4",
        script: Mapping[str | bytes, ScriptValue] | None = None,
        version: str = "040700",
        ra_hours: float = 0.0,
        dec_deg: float = 0.0,
        tracking_rate_qas: int = 60,  # ~sidereal: 15.041 arcsec/s
        tracking_mode: int = 2,  # equatorial
        alignment_stars: int = 0,
        slewing: bool = False,
        slew_polls: int = 2,
        fail_open: LinkError | None = None,
    ) -> None:
        super().__init__(site=site, clock=clock, protocol=protocol)
        if firmware not in ("v3", "v4"):
            raise ValueError(f"firmware must be 'v3' or 'v4', got {firmware!r}")
        #: Dialect the emulated mount speaks (what autodetect should find).
        self.firmware = firmware
        self.script = {
            codec.coerce_command_body(k): v for k, v in dict(script or {}).items()
        }
        self.version = version
        self.ra_hours = ra_hours
        self.dec_deg = dec_deg
        self.tracking_rate_qas = tracking_rate_qas
        self.tracking_mode = tracking_mode
        self.alignment_stars = alignment_stars
        self.slewing = slewing
        #: How many ``:L#`` queries answer "1" before the mock reports arrival.
        self.slew_polls = slew_polls
        self._target_ra = ra_hours
        self._target_dec = dec_deg
        self._slew_remaining = slew_polls if slewing else 0
        #: Per-axis motion state (keyed by the :P axis byte 0x10/0x11);
        #: :attr:`slewing` is the aggregate.
        self._axis_slewing = {codec.AXIS_RA_AZM: slewing, codec.AXIS_DEC_ALT: slewing}
        #: True while the current slew is a goto (auto-arrives after
        #: ``slew_polls`` polls); False for a manual nudge (never auto-arrives).
        self._goto_slew = slewing
        #: Decoded manual slews from rate>0 :P commands: (direction, mode, rate).
        self.nudges: list[tuple[str, int, int]] = []
        #: Az/Alt target of a running ``:b…#`` goto (None when not slewing
        #: in Az/Alt), and whether that target is the park position.
        self._target_azm_alt: tuple[float, float] | None = None
        self._park_pending = False
        self.fail_open = fail_open
        #: Raw command bytes sent by the client (``:GR#`` etc.).
        self.sent: list[bytes] = []
        #: Command bodies sent by the client (``b"GR"`` etc.).
        self.commands: list[bytes] = []
        #: (ra_hours, dec_deg) of every sync command received.
        self.syncs: list[tuple[float, float]] = []
        #: Raw reply bytes the mock produced (``None`` for fire-and-forget
        #: commands that were applied silently, keeping the list aligned
        #: with :attr:`sent`/:attr:`commands`).
        self.replies: list[bytes | None] = []
        self.connect_count = 0
        #: Site/time values pushed via the dialect's set commands.
        self.site_state: dict[str, Any] = {}
        self._connected = False

    @property
    def firmware_dialect(self) -> Dialect:
        return Dialect(self.firmware)

    @property
    def is_connected(self) -> bool:
        return self._connected

    def _open(self) -> None:
        if self.fail_open is not None:
            raise self.fail_open
        self._connected = True
        self.connect_count += 1

    def _close(self) -> None:
        self._connected = False

    def _transact(self, wire: bytes) -> bytes:
        if not self._connected:
            raise NotConnectedError("mock mount is not connected")
        self.sent.append(wire)
        body = wire[1:-1] if wire.startswith(b":") and wire.endswith(b"#") else wire
        self.commands.append(body)
        raw = self._reply_for(body)
        self.replies.append(raw)
        return raw

    def _send_only(self, wire: bytes) -> None:
        if not self._connected:
            raise NotConnectedError("mock mount is not connected")
        self.sent.append(wire)
        body = wire[1:-1] if wire.startswith(b":") and wire.endswith(b"#") else wire
        self.commands.append(body)
        self._reply_for(body)  # apply side effects (site state etc.)
        self.replies.append(None)  # no ack: applied silently, like the live firmware

    def _drain_ack(self, timeout: float) -> bytes:
        # the mock emulates the live old v3 firmware: :W/:H are applied
        # silently, no ack is ever sent
        raise LinkTimeout("mock mount does not ack fire-and-forget commands")

    def link_description(self) -> str:
        return f"mock://mount/{self.firmware}"

    # -- goto / slew emulation ------------------------------------------------

    def _set_axis_slew(self, axis: int, moving: bool) -> None:
        self._axis_slewing[axis] = moving
        self.slewing = any(self._axis_slewing.values())

    def _abort_all_motion(self) -> None:
        """Emulate ``:M#`` (abort): halt every axis, goto or manual nudge."""
        for axis in self._axis_slewing:
            self._axis_slewing[axis] = False
        self.slewing = False
        self._goto_slew = False

    def _start_slew(self, ra_hours: float, dec_deg: float) -> None:
        self._target_ra = ra_hours
        self._target_dec = dec_deg
        self._goto_slew = True
        self._slew_remaining = self.slew_polls
        self._set_axis_slew(codec.AXIS_RA_AZM, True)
        self._set_axis_slew(codec.AXIS_DEC_ALT, True)

    def _start_azm_alt_slew(self, azm_deg: float, alt_deg: float) -> None:
        """Emulate a ``:bXXXXXXXX,XXXXXXXX#`` Az/Alt goto: a goto slew that
        auto-arrives (RA/Dec position is left unchanged — the mock only
        models equatorial position); if the target is the park position
        (Az 0°, Alt 90°), the mock reports parked on arrival."""
        self._target_azm_alt = (azm_deg, alt_deg)
        self._park_pending = (azm_deg, alt_deg) == (codec.PARK_AZM_DEG, codec.PARK_ALT_DEG)
        self._start_slew(self.ra_hours, self.dec_deg)

    def _handle_tracking_or_park(self, command: bytes) -> bytes | None:
        """Handle ``:T chr(mode)#`` (set tracking mode, both dialects) and
        the 18-byte ``:bXXXXXXXX,XXXXXXXX#`` Az/Alt goto (used for parking).

        Returns the ack reply, or None if ``command`` is neither.
        """
        if (
            command.startswith(codec.CMD_SET_TRACKING_MODE)
            and len(command) == 2
            and command[1] <= 3
        ):
            self.tracking_mode = command[1]
            if command[1] > 0:
                self._parked = False  # re-enabling tracking unparks (INDI UnPark)
            return self._ack()
        if command.startswith(codec.CMD_GOTO_AZM_ALT) and len(command) == 18:
            try:
                azm_deg, alt_deg = codec.parse_azm_alt_hex(command[1:].decode("ascii"))
            except codec.ProtocolError:
                return _error(3)  # invalid character
            self._start_azm_alt_slew(azm_deg, alt_deg)
            return self._ack()
        return None

    def _handle_motor_passthrough(self, command: bytes) -> None:
        """Emulate an 8-byte ``:P`` body: ``P <mode> <axis> <dir> <b4..b7>``.

        Mode 2 = fixed rate (byte 4 = handset rate index, 0 = stop);
        mode 3 = variable rate (bytes 4..5 = 16-bit BE quarter-arcsec/s).
        Rate 0 stops that axis; rate > 0 starts a manual slew that never
        auto-arrives (unlike a goto) and is recorded in :attr:`nudges`.
        """
        mode, axis, dir_byte = command[1], command[2], command[3]
        if mode == 2:
            rate = command[4]
        elif mode == 3:
            rate = (command[4] << 8) | command[5]
        else:
            return  # unknown mode: ack but ignore
        if rate == 0:
            self._set_axis_slew(axis, False)
            return
        self._goto_slew = False  # manual nudge: slews until explicitly stopped
        self._set_axis_slew(axis, True)
        direction = codec.decode_passthrough_direction(axis, dir_byte)
        self.nudges.append((direction.value, mode, rate))

    def _poll_slew(self) -> bool:
        """Answer one slewing query (``:L#``); a goto auto-arrives after
        ``slew_polls`` polls by snapping the position to the target, while a
        manual nudge keeps answering "1" until stopped."""
        if not self.slewing:
            return False
        if not self._goto_slew:
            return True  # manual nudge: no auto-arrive
        if self._slew_remaining > 0:
            self._slew_remaining -= 1
            return True
        self._axis_slewing[codec.AXIS_RA_AZM] = False
        self._axis_slewing[codec.AXIS_DEC_ALT] = False
        self.slewing = False
        self.ra_hours, self.dec_deg = self._target_ra, self._target_dec
        self._target_azm_alt = None
        if self._park_pending:
            # arrived at the park position (Az 0°, Alt 90°): parked
            self._parked = True
            self._park_pending = False
        return False

    def _record_sync(self, ra_hours: float, dec_deg: float) -> None:
        """Emulate one sync: remember the synced position and count one
        alignment star (the mount caps at a 3-star alignment)."""
        self.syncs.append((ra_hours, dec_deg))
        self.ra_hours, self.dec_deg = ra_hours, dec_deg
        self.alignment_stars = min(3, self.alignment_stars + 1)

    # -- scriptable reply dispatch ------------------------------------------

    def _reply_for(self, command: bytes) -> bytes:
        if command in self.script:
            return _normalize_reply(self.script[command], command, self.firmware_dialect)
        if self.firmware == "v3":
            return self._reply_v3(command)
        return self._reply_v4(command)

    def _ack(self) -> bytes:
        """Empty success ack in the firmware's framing: ``#`` (v3) / ``=#`` (v4)."""
        return _bare("") if self.firmware == "v3" else _ok("")

    def _handle_abort_or_passthrough(self, command: bytes) -> bytes | None:
        """Handle ``:M#`` (abort) and 8-byte ``:P…#`` (motor passthrough).

        Returns the ack reply, or None if ``command`` is neither.
        """
        if command == codec.CMD_ABORT_SLEW:
            self._abort_all_motion()
            return self._ack()
        if command.startswith(codec.CMD_MOTOR_PASSTHROUGH) and len(command) == 8:
            self._handle_motor_passthrough(command)
            return self._ack()
        return None

    def _reply_v3(self, command: bytes) -> bytes:
        if command == codec.CMD_VERSION:
            return _bare(self.version)
        handled = self._handle_tracking_or_park(command)
        if handled is not None:
            return handled
        if command == codec.V3_CMD_RA_DEC:
            return _bare(codec.format_ra_dec_hex(self.ra_hours, self.dec_deg))
        if command == codec.V3_CMD_RA_DEC_PRECISE:
            return _bare(codec.format_ra_dec_hex_precise(self.ra_hours, self.dec_deg))
        if command == codec.V3_CMD_TRACKING_MODE:
            return _bare(chr(self.tracking_mode))
        if command == codec.V3_CMD_ALIGNMENT:
            return _bare(chr(1 if self.alignment_stars > 0 else 0))
        if command == codec.V3_CMD_SLEWING:
            return _bare("1" if self._poll_slew() else "0")
        if command.startswith(codec.V3_CMD_GOTO_PRECISE) and len(command) == 18:
            # :r<ra 8 hex>,<dec 8 hex># — precise GOTO RA/DEC, bare '#' ack
            try:
                ra, dec = codec.parse_ra_dec_hex_precise(command[1:].decode("ascii"))
            except codec.ProtocolError:
                return _error(3)  # invalid character
            self._start_slew(ra, dec)
            return _bare("")
        if command.startswith(codec.V3_CMD_SYNC_PRECISE) and len(command) == 18:
            # :s<ra 8 hex>,<dec 8 hex># — precise SYNC RA/DEC, bare '#' ack
            try:
                ra, dec = codec.parse_ra_dec_hex_precise(command[1:].decode("ascii"))
            except codec.ProtocolError:
                return _error(3)  # invalid character
            self._record_sync(ra, dec)
            return _bare("")
        if command.startswith(codec.V3_CMD_SET_LOCATION) and len(command) == 9:
            self.site_state["location_bytes"] = command[1:]
            lat_d, lat_m, lat_s, ns, lon_d, lon_m, lon_s, ew = command[1:]
            self.site_state["latitude"] = (lat_d, lat_m, lat_s, "S" if ns else "N")
            self.site_state["longitude"] = (lon_d, lon_m, lon_s, "W" if ew else "E")
            return _bare("")
        if command.startswith(codec.V3_CMD_SET_TIME) and len(command) == 9:
            self.site_state["time_bytes"] = command[1:]
            h, m, s, month, day, year, offset, dst = command[1:]
            if offset > 200:
                offset -= 256
            self.site_state["time"] = {
                "hour": h,
                "minute": m,
                "second": s,
                "month": month,
                "day": day,
                "year": 2000 + year,
                "utc_offset_hours": offset,
                "dst": bool(dst),
            }
            return _bare("")
        handled = self._handle_abort_or_passthrough(command)
        if handled is not None:
            return handled
        return _error(0)  # unknown command

    def _reply_v4(self, command: bytes) -> bytes:
        if command == codec.CMD_VERSION:
            return _ok(self.version)
        if command.startswith(codec.V4_CMD_TRACKING_RATE) and len(command) == 8:
            # :GTxxxxxx# — set the tracking rate (6-hex quarter-arcsec/s);
            # the bare :GT# query is handled below.  v3 has no rate command.
            try:
                self.tracking_rate_qas = codec.parse_tracking_rate(command[2:].decode("ascii"))
            except codec.ProtocolError:
                return _error(3)  # invalid character
            return _ok("")
        # :T chr(mode)# (tracking) must be checked before the :T±hh# timezone setter
        handled = self._handle_tracking_or_park(command)
        if handled is not None:
            return handled
        if command.startswith(codec.V4_CMD_SET_TARGET_RA) and len(command) > 2:
            # :SrHH:MM:SS# — stage the goto target RA
            try:
                self._target_ra = codec.parse_hms(command[2:].decode("ascii"))
            except codec.ProtocolError:
                return _error(3)  # invalid character
            return _ok("")
        if command.startswith(codec.V4_CMD_SET_TARGET_DEC) and len(command) > 2:
            # :Sd±DD*MM'SS# — stage the goto target Dec
            try:
                self._target_dec = codec.parse_dms(command[2:].decode("ascii"))
            except codec.ProtocolError:
                return _error(3)  # invalid character
            return _ok("")
        if command == codec.V4_CMD_GOTO:
            # :MS# — slew to the staged :Sr/:Sd target
            self._start_slew(self._target_ra, self._target_dec)
            return _ok("")
        if command == codec.V4_CMD_SYNC:
            # :CM# — sync to the staged :Sr/:Sd target; '=0#' on success
            self._record_sync(self._target_ra, self._target_dec)
            return _ok("0")
        if command == codec.V4_CMD_RA:
            return _ok(codec.format_hms(self.ra_hours))
        if command == codec.V4_CMD_DEC:
            return _ok(codec.format_dms(self.dec_deg))
        if command == codec.V4_CMD_TRACKING_RATE:
            return _ok(f"{self.tracking_rate_qas:06X}")
        if command == codec.V4_CMD_TRACKING_MODE:
            return _ok(str(self.tracking_mode))
        if command == codec.V4_CMD_ALIGNMENT:
            return _ok(str(self.alignment_stars))
        if command == codec.V4_CMD_SLEWING:
            return _ok("1" if self._poll_slew() else "0")
        if command.startswith(b"W"):
            self.site_state["longitude"] = command[1:].decode("ascii")
            return _ok("")
        if command.startswith(b"S") and len(command) > 1 and command[1:2] in (b"+", b"-"):
            self.site_state["latitude"] = command[1:].decode("ascii")
            return _ok("")
        if command.startswith(b"T"):
            self.site_state["timezone"] = command[1:].decode("ascii")
            return _ok("")
        if command.startswith(b"h"):
            self.site_state["date"] = command[1:].decode("ascii")
            return _ok("")
        if command.startswith(b"s"):
            self.site_state["time"] = command[1:].decode("ascii")
            return _ok("")
        handled = self._handle_abort_or_passthrough(command)
        if handled is not None:
            return handled
        return _error(0)  # unknown command
