"""MountClient: the link-layer interface to a SynScan mount.

A :class:`MountClient` sends SynScan ``':'``-commands and reads
``'#'``-terminated replies.  Two implementations:

* :class:`SynScanClient` — real mount over a :mod:`.transport` (TCP
  :4030 primary, UDP :11880 fallback);
* :class:`.mock_mount.MockMount` — scriptable in-process double for tests.

On every :meth:`MountClient.connect` the client pushes the configured
site (longitude, latitude, timezone) and the local date/time to the
mount, per the protocol's set-long/lat/timezone/time commands.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..config import Config, SiteConfig
from . import codec
from .codec import Reply
from .errors import MountError, NotConnectedError
from .transport import Transport, make_transport

#: Tracking modes reported by the ``t`` command.
TRACKING_MODES = {0: "off", 1: "alt-az", 2: "equatorial", 3: "PEC"}


@dataclass(frozen=True)
class MountStatus:
    """Snapshot of the mount state queried by the ``status`` command."""

    ra_hours: float
    dec_deg: float
    tracking_mode: int
    tracking_rate_qas: int  # quarter-arcseconds per second
    alignment_stars: int  # 0 = not aligned, else 1..3 star alignment
    slewing: bool

    @property
    def tracking_mode_name(self) -> str:
        return TRACKING_MODES.get(self.tracking_mode, f"mode {self.tracking_mode}")

    @property
    def tracking_rate_arcsec_per_sec(self) -> float:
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
    ) -> None:
        self.site = site
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))

    def now(self) -> datetime:
        """Current time from the (injectable) clock."""
        return self._clock()

    @property
    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def _open(self) -> None: ...

    @abstractmethod
    def _close(self) -> None: ...

    def connect(self) -> None:
        """Open the link and push site coordinates + local time to the mount.

        The site/time push happens on *every* connect (idempotent on the
        mount) so a freshly (re)connected mount always runs with our clock
        and location.
        """
        if self.is_connected:
            return
        self._open()
        if self.site is not None:
            self.push_site_and_time(self.site, self._clock())

    def disconnect(self) -> None:
        if self.is_connected:
            self._close()

    @abstractmethod
    def send_raw(self, command: str) -> Reply:
        """Send a command body (without ``:``/``#``) and return the reply."""

    def send(self, command: str) -> str:
        """Send a command and return the payload; raise on error replies."""
        reply = self.send_raw(command)
        if not reply.ok:
            code = reply.error_code
            raise MountError(code if code is not None else -1, codec.describe_error(code))
        return reply.payload

    def link_description(self) -> str:
        """Human-readable description of the link endpoint."""
        return "mount"

    # -- high-level queries -------------------------------------------------

    def get_version(self) -> str:
        return codec.format_version(self.send(codec.cmd_get_version()))

    def get_ra_hours(self) -> float:
        return codec.parse_hms(self.send(codec.cmd_get_ra()))

    def get_dec_deg(self) -> float:
        return codec.parse_dms(self.send(codec.cmd_get_dec()))

    def get_ra_dec(self) -> tuple[float, float]:
        return self.get_ra_hours(), self.get_dec_deg()

    def get_tracking_rate_qas(self) -> int:
        return codec.parse_tracking_rate(self.send(codec.cmd_get_tracking_rate()))

    def get_tracking_mode(self) -> int:
        return int(self.send(codec.cmd_get_tracking_mode()), 10)

    def get_alignment_stars(self) -> int:
        return int(self.send(codec.cmd_get_alignment()), 10)

    def is_slewing(self) -> bool:
        return self.send(codec.cmd_is_slewing()) == "1"

    def get_status(self) -> MountStatus:
        return MountStatus(
            ra_hours=self.get_ra_hours(),
            dec_deg=self.get_dec_deg(),
            tracking_mode=self.get_tracking_mode(),
            tracking_rate_qas=self.get_tracking_rate_qas(),
            alignment_stars=self.get_alignment_stars(),
            slewing=self.is_slewing(),
        )

    # -- site / time setters (pushed on every connect) ----------------------

    def set_longitude(self, longitude: float) -> None:
        self.send(codec.cmd_set_longitude(longitude))

    def set_latitude(self, latitude: float) -> None:
        self.send(codec.cmd_set_latitude(latitude))

    def set_timezone_offset(self, offset: timedelta) -> None:
        self.send(codec.cmd_set_timezone(offset))

    def set_local_date(self, local: datetime) -> None:
        self.send(codec.cmd_set_date(local))

    def set_local_time(self, local: datetime) -> None:
        self.send(codec.cmd_set_time(local))

    def push_site_and_time(self, site: SiteConfig, now: datetime) -> None:
        """Push longitude, latitude, timezone, local date and local time."""
        local = site.local_time(now)
        self.set_longitude(site.longitude)
        self.set_latitude(site.latitude)
        self.set_timezone_offset(local.utcoffset() or timedelta(0))
        self.set_local_date(local)
        self.set_local_time(local)


class SynScanClient(MountClient):
    """MountClient over a real :class:`~.transport.Transport`."""

    def __init__(
        self,
        transport: Transport,
        *,
        site: SiteConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(site=site, clock=clock)
        self._transport = transport

    @property
    def is_connected(self) -> bool:
        return self._transport.is_open

    def _open(self) -> None:
        self._transport.open()

    def _close(self) -> None:
        self._transport.close()

    def send_raw(self, command: str) -> Reply:
        if not self.is_connected:
            raise NotConnectedError("not connected to a mount (run connect first)")
        self._transport.sendall(codec.encode_command(command))
        return codec.parse_reply(self._transport.read_reply())

    def link_description(self) -> str:
        return f"{self._transport.label}://{self._transport.describe()}"


def build_client(
    config: Config, clock: Callable[[], datetime] | None = None
) -> MountClient:
    """Build a real :class:`SynScanClient` from the loaded config."""
    return SynScanClient(
        make_transport(config), site=config.site, clock=clock
    )
