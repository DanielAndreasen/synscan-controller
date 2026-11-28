"""MountClient: the link-layer interface to a SynScan mount.

A :class:`MountClient` sends SynScan ``':'``-commands and reads
``'#'``-terminated replies.  Two implementations:

* :class:`SynScanClient` — real mount over a :mod:`.transport` (TCP
  :4030 primary, UDP :11880 fallback);
* :class:`.mock_mount.MockMount` — scriptable in-process double for tests.

The mount's protocol dialect (v3 hex / v4 ASCII, see :mod:`.codec`) is
auto-detected on :meth:`MountClient.connect` by sending ``:V#`` and
inspecting the reply shape, unless forced via ``protocol="v3"|"v4"``.
On every connect the client then pushes the configured site
(longitude, latitude, timezone) and the local date/time to the mount,
using the commands of the detected dialect.
"""

from __future__ import annotations

import math
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from ..config import Config, SiteConfig
from . import codec
from .codec import Dialect, ProtocolDialect, Reply, SlewDirection
from .errors import LinkTimeout, MountError, NotConnectedError
from .transport import Transport, make_transport

#: Tracking modes reported by the tracking-mode query (both dialects).
TRACKING_MODES = {0: "off", 1: "alt-az", 2: "equatorial", 3: "PEC"}

#: Default nudge (directional slew) rate: ~1x sidereal, gentle for centering.
DEFAULT_NUDGE_RATE_ARCSEC_PER_SEC = 15.041

#: Tracking mode used by ``track on``/``unpark`` when the mount reports
#: mode 0 (off): equatorial (2).
DEFAULT_TRACKING_MODE = 2


@dataclass(frozen=True)
class MountStatus:
    """Snapshot of the mount state queried by the ``status`` command."""

    ra_hours: float
    dec_deg: float
    tracking_mode: int
    tracking_rate_qas: int | None  # quarter-arcseconds per second; None in v3 (no such query)
    alignment_stars: int  # 0 = not aligned, else 1..3 star alignment (v3: 0/1)
    slewing: bool
    #: Parked state as tracked by this client; None = unknown (neither the
    #: v3 nor the v4 protocol has a parked-state query).
    parked: bool | None = None

    @property
    def tracking_mode_name(self) -> str:
        return TRACKING_MODES.get(self.tracking_mode, f"mode {self.tracking_mode}")

    @property
    def tracking_rate_arcsec_per_sec(self) -> float | None:
        if self.tracking_rate_qas is None:
            return None
        return self.tracking_rate_qas / 4

    @property
    def aligned(self) -> bool:
        return self.alignment_stars > 0


class MountClient(ABC):
    """Interface to a SynScan mount (real or mock)."""

    def __init__(
        self,
        *,
        site: SiteConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        protocol: str = "auto",
    ) -> None:
        if protocol not in codec.PROTOCOL_SETTINGS:
            raise ValueError(
                f"protocol must be one of {codec.PROTOCOL_SETTINGS}, got {protocol!r}"
            )
        self.site = site
        self.protocol = protocol
        self.dialect: ProtocolDialect | None = None
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        #: Parked state tracked client-side (no parked query exists in either
        #: protocol dialect); None = unknown (not parked/unparked this session).
        self._parked: bool | None = None

    def now(self) -> datetime:
        """Current time from the (injectable) clock."""
        return self._clock()

    @property
    def dialect_name(self) -> str:
        """``"v3"``/``"v4"`` once connected, else ``"unknown"``."""
        return self.dialect.name.value if self.dialect is not None else "unknown"

    @property
    def parked(self) -> bool | None:
        """Parked state as tracked by this client (None = unknown: neither
        the v3 nor the v4 protocol has a parked-state query)."""
        return self._parked

    @property
    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def _open(self) -> None: ...

    @abstractmethod
    def _close(self) -> None: ...

    @abstractmethod
    def _transact(self, wire: bytes) -> bytes:
        """Send framed command bytes, return the raw ``'#'``-terminated reply."""

    @abstractmethod
    def _send_only(self, wire: bytes) -> None:
        """Send framed command bytes without reading a reply."""

    @abstractmethod
    def _drain_ack(self, timeout: float) -> bytes:
        """Read one reply with a short timeout (to consume an optional ack)."""

    def send_quiet(self, command: bytes | str, *, ack_timeout: float = 0.25) -> None:
        """Send a command body (without ``:``/``#``) fire-and-forget.

        Some firmware applies v3 ``:W``/``:H`` without sending an ack (seen
        live on an EQ3 SynScan behind the WiFi adapter).  The ack is drained
        with a short-timeout read when present and the timeout swallowed
        otherwise, so the reply stream stays in sync either way.
        """
        self._send_only(codec.encode_command(command))
        try:
            self._drain_ack(ack_timeout)
        except LinkTimeout:
            pass  # no ack: the command was applied silently

    def connect(self) -> None:
        """Open the link, detect the protocol dialect, push site + time.

        With ``protocol="auto"`` the dialect is detected from the ``:V#``
        reply shape (see :func:`codec.sniff_dialect`).  The site/time push
        happens on *every* connect (idempotent on the mount) so a freshly
        (re)connected mount always runs with our clock and location.
        """
        if self.is_connected:
            return
        self._open()
        if self.protocol == "auto":
            self.dialect = self._detect_dialect()
        else:
            self.dialect = codec.get_dialect(self.protocol)
        if self.site is not None:
            self.push_site_and_time(self.site, self._clock())

    def _detect_dialect(self) -> ProtocolDialect:
        raw = self._transact(codec.encode_command(codec.CMD_VERSION))
        if raw.endswith(b"#") and raw[:-1].startswith(b"!"):
            # error replies are '!'-prefixed in both dialects
            reply = codec.parse_reply(raw, Dialect.V4)
            code = reply.error_code
            raise MountError(code if code is not None else -1, codec.describe_error(code))
        return codec.DIALECTS[codec.sniff_dialect(raw)]

    def disconnect(self) -> None:
        if self.is_connected:
            self._close()

    def send_raw(self, command: bytes | str) -> Reply:
        """Send a command body (without ``:``/``#``) and return the reply."""
        if not self.is_connected or self.dialect is None:
            raise NotConnectedError("not connected to a mount (run connect first)")
        wire = codec.encode_command(command)
        return self.dialect.parse_reply(self._transact(wire))

    def send(self, command: bytes | str) -> str:
        """Send a command and return the payload; raise on error replies."""
        reply = self.send_raw(command)
        if not reply.ok:
            code = reply.error_code  # ProtocolError on a non-hex code
            raise MountError(code if code is not None else -1, codec.describe_error(code))
        return reply.payload

    def link_description(self) -> str:
        """Human-readable description of the link endpoint."""
        return "mount"

    # -- high-level queries (delegated to the detected dialect) -------------

    def _d(self) -> ProtocolDialect:
        if self.dialect is None:
            raise NotConnectedError("not connected to a mount (run connect first)")
        return self.dialect

    def get_version(self) -> str:
        return self._d().read_version(self.send)

    def get_ra_dec(self) -> tuple[float, float]:
        return self._d().read_ra_dec(self.send)

    def get_ra_hours(self) -> float:
        return self.get_ra_dec()[0]

    def get_dec_deg(self) -> float:
        return self.get_ra_dec()[1]

    def get_tracking_mode(self) -> int:
        return self._d().read_tracking_mode(self.send)

    def get_tracking_rate_qas(self) -> int | None:
        return self._d().read_tracking_rate(self.send)

    def get_alignment_stars(self) -> int:
        return self._d().read_alignment_stars(self.send)

    def is_slewing(self) -> bool:
        return self._d().read_slewing(self.send)

    def get_status(self) -> MountStatus:
        ra_hours, dec_deg = self.get_ra_dec()
        return MountStatus(
            ra_hours=ra_hours,
            dec_deg=dec_deg,
            tracking_mode=self.get_tracking_mode(),
            tracking_rate_qas=self.get_tracking_rate_qas(),
            alignment_stars=self.get_alignment_stars(),
            slewing=self.is_slewing(),
            parked=self._parked,
        )

    # -- goto (slew to equatorial coordinates) -------------------------------

    def goto(self, ra_hours: float, dec_deg: float) -> None:
        """Start a slew to equatorial coordinates (RA in hours, Dec in degrees).

        The target is validated *before* anything is sent (RA 0..24 h,
        Dec -90..+90 deg; raises :class:`~.codec.ProtocolError` otherwise),
        then the goto sequence of the detected dialect is sent — v3: a
        single precise ``:rXXXXXXXX,XXXXXXXX#`` command; v4:
        ``:SrHH:MM:SS#`` + ``:Sd±DD*MM'SS#`` + ``:MS#``.  Follow the slew
        with :meth:`is_slewing` or :meth:`wait_for_arrival`.
        """
        codec.validate_ra_dec(ra_hours, dec_deg)
        self._d().goto_target(self.send, ra_hours=ra_hours, dec_deg=dec_deg)

    def sync(self, ra_hours: float, dec_deg: float) -> None:
        """Sync the mount on an object the user has centered (J2000 RA/Dec).

        Sends the sync command of the detected dialect — v3: a single
        precise ``:sXXXXXXXX,XXXXXXXX#``; v4: ``:Sr…#`` + ``:Sd…#`` +
        ``:CM#`` (reply ``=0#`` on success).  Used by the CLI ``align``
        procedure after the user confirms the star is centered.
        """
        codec.validate_ra_dec(ra_hours, dec_deg)
        self._d().sync_target(self.send, ra_hours=ra_hours, dec_deg=dec_deg)

    # -- nudge (directional slew) + stop --------------------------------------

    def nudge(
        self,
        direction: SlewDirection | str,
        *,
        rate_arcsec_per_sec: float = DEFAULT_NUDGE_RATE_ARCSEC_PER_SEC,
        seconds: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Start a directional slew (nudge) for centering, e.g. ``nudge("N")``.

        Semantics (documented): the slew runs at ``rate_arcsec_per_sec``
        (default ~sidereal) until it is stopped — by :meth:`stop`, a
        :meth:`goto`, or another nudge.  If ``seconds`` is given, the slew
        is *held* for that many seconds and then stopped automatically (a
        "pulse"), sleeping via ``sleep`` (injectable for tests).

        Sends the ``:P`` motor-passthrough command of the detected dialect
        (same bytes in v3 and v4; see :mod:`.codec`).  Direction, rate and
        ``seconds`` are all validated *before* anything is sent; violations
        raise :class:`~.codec.ProtocolError` and leave the mount untouched.
        """
        direction = codec.coerce_slew_direction(direction)
        codec.validate_slew_rate(rate_arcsec_per_sec)
        if seconds is not None and (
            not isinstance(seconds, (int, float))
            or isinstance(seconds, bool)
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            raise codec.ProtocolError(
                f"seconds must be a positive finite number, got {seconds!r}"
            )
        self._d().start_slew(self.send, direction=direction, rate_arcsec_per_sec=rate_arcsec_per_sec)
        if seconds is not None:
            sleep(seconds)
            self.stop()

    def stop(self) -> None:
        """Immediately halt all motion.

        Aborts any in-progress slew — including a running goto — by sending
        the dialect's stop sequence: ``:M#`` (Cancel GOTO / abort) plus a
        rate-0 ``:P`` on each motor axis (both dialects, same bytes).
        """
        self._d().stop_motion(self.send)

    # -- tracking on/off + rates ---------------------------------------------

    def set_tracking_mode(self, mode: int) -> None:
        """Set the tracking mode (0=off, 1=alt-az, 2=equatorial, 3=PEC).

        Sends ``:T chr(mode)#`` in both dialects (SSAP-F-160414V1-EN; INDI
        synscandriver.cpp drives v4 mounts the same way).  The mode is
        validated *before* anything is sent.
        """
        self._d().set_tracking_mode(self.send, mode)

    def _tracking_mode_or_default(self) -> int:
        """Current tracking mode; :data:`DEFAULT_TRACKING_MODE` if off."""
        mode = self.get_tracking_mode()
        return mode if mode != codec.TRACKING_MODE_OFF else DEFAULT_TRACKING_MODE

    def track_on(self) -> int:
        """Enable tracking: re-assert the current mode (equatorial if the
        mount reports tracking off).  Returns the mode enabled."""
        mode = self._tracking_mode_or_default()
        self.set_tracking_mode(mode)
        return mode

    def track_off(self) -> None:
        """Disable tracking (``:T chr(0)#`` in both dialects)."""
        self.set_tracking_mode(codec.TRACKING_MODE_OFF)

    def set_tracking_rate(self, name: str) -> int:
        """Set a named tracking rate (``sidereal``/``lunar``/``solar``).

        Returns the rate in quarter-arcsec/s.  The name is validated before
        anything is sent; on the v3 protocol (which has no tracking-rate
        command at all) this raises :class:`~.codec.ProtocolError` and sends
        nothing.  On v4 it sends ``:GTxxxxxx#``.
        """
        qas = codec.tracking_rate_qas(name)
        self._d().set_tracking_rate(self.send, qas)
        return qas

    # -- park / unpark ---------------------------------------------------------

    def park(self, *, poll_interval: float = 1.0, timeout: float = 300.0) -> MountStatus:
        """Park the mount: stop tracking, slew to the home position
        (Az 0°, Alt 90° — ``:T chr(0)#`` + ``:b00000000,40000000#``, INDI
        synscandriverlegacy.cpp Park()), and wait for arrival.

        Neither dialect has a park command or a parked-state query, so the
        parked flag is tracked client-side (:attr:`parked`) once the slew
        has arrived.  Returns the final :class:`MountStatus`.
        """
        self._d().park(self.send)
        status = self.wait_for_arrival(poll_interval=poll_interval, timeout=timeout)
        self._parked = True
        return replace(status, parked=True)

    def unpark(self) -> int:
        """Unpark: re-enable tracking at the current mode (equatorial if
        off) — ``:T chr(mode)#``, like INDI UnPark().  Returns the mode."""
        mode = self._tracking_mode_or_default()
        self._d().unpark(self.send, mode)
        self._parked = False
        return mode

    def wait_for_arrival(
        self, *, poll_interval: float = 1.0, timeout: float = 300.0
    ) -> MountStatus:
        """Poll the slewing query (``:L#`` in both dialects) until the mount
        reports arrival, then return the final :class:`MountStatus`.

        Raises :class:`~.errors.LinkTimeout` if the slew has not finished
        within ``timeout`` seconds.
        """
        deadline = time.monotonic() + timeout
        while self.is_slewing():
            if time.monotonic() >= deadline:
                raise LinkTimeout(
                    f"mount still slewing after {timeout:g} s (goto did not complete)"
                )
            time.sleep(poll_interval)
        return self.get_status()

    # -- site / time push (on every connect, in the detected dialect) -------

    def push_site_and_time(self, site: SiteConfig, now: datetime) -> None:
        """Push longitude, latitude, timezone, local date and local time."""
        local = site.local_time(now)
        self._d().push_site_and_time(
            self.send,
            longitude=site.longitude,
            latitude=site.latitude,
            local=local,
            utc_offset=local.utcoffset() or timedelta(0),
            send_quiet=self.send_quiet,
        )


class SynScanClient(MountClient):
    """MountClient over a real :class:`~.transport.Transport`."""

    def __init__(
        self,
        transport: Transport,
        *,
        site: SiteConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        protocol: str = "auto",
    ) -> None:
        super().__init__(site=site, clock=clock, protocol=protocol)
        self._transport = transport

    @property
    def is_connected(self) -> bool:
        return self._transport.is_open

    def _open(self) -> None:
        self._transport.open()

    def _close(self) -> None:
        self._transport.close()

    def _transact(self, wire: bytes) -> bytes:
        if not self.is_connected:
            raise NotConnectedError("not connected to a mount (run connect first)")
        self._transport.sendall(wire)
        return self._transport.read_reply()

    def _send_only(self, wire: bytes) -> None:
        if not self.is_connected:
            raise NotConnectedError("not connected to a mount (run connect first)")
        self._transport.sendall(wire)

    def _drain_ack(self, timeout: float) -> bytes:
        if not self.is_connected:
            raise NotConnectedError("not connected to a mount (run connect first)")
        return self._transport.read_reply(timeout)

    def link_description(self) -> str:
        return f"{self._transport.label}://{self._transport.describe()}"


def build_client(
    config: Config, clock: Callable[[], datetime] | None = None
) -> MountClient:
    """Build a real :class:`SynScanClient` from the loaded config."""
    return SynScanClient(
        make_transport(config), site=config.site, clock=clock, protocol=config.protocol
    )
