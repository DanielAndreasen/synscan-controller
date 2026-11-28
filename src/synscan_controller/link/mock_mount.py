"""MockMount: a scriptable in-process test double for a SynScan mount.

Implements the same :class:`~.client.MountClient` interface as the real
:class:`~.client.SynScanClient`, so tests (unit and CLI/capsys) exercise
the real client logic against it.  The mock

* records every command as raw wire bytes (:attr:`sent`) and as a body
  string (:attr:`commands`), and every reply it produced (:attr:`replies`);
* answers the standard command set from its mutable state
  (``ra_hours``, ``dec_deg``, ``tracking_rate_qas``, ``tracking_mode``,
  ``alignment_stars``, ``slewing``, ``version``);
* records the site/timezone/date/time pushed by ``connect()`` in
  :attr:`site_state`;
* is scriptable: ``script={"GR": "=12:34:56#"}`` overrides a reply — the
  value may be a full raw reply (``=...#`` / ``!...#``), a bare payload
  (``12:34:56``), or a callable ``(command) -> str``;
* can simulate an unreachable mount with ``fail_open=LinkUnreachable(...)``.

Example::

    mount = MockMount(site=cfg.site, script={"L": "1"})
    mount.connect()                      # pushes site + local time
    assert mount.send("GR") == "12:34:56"
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime

from ..config import SiteConfig
from . import codec
from .client import MountClient
from .codec import Reply
from .errors import LinkError, NotConnectedError

ScriptValue = str | bytes | Callable[[str], str]


def _ok(payload: str) -> bytes:
    return f"{codec.OK_PREFIX}{payload}{codec.REPLY_TERMINATOR}".encode("ascii")


def _error(code: int) -> bytes:
    return f"{codec.ERROR_PREFIX}{code:X}{codec.REPLY_TERMINATOR}".encode("ascii")


def _normalize_reply(value: ScriptValue, command: str) -> bytes:
    if isinstance(value, Callable):  # collections.abc.Callable, for narrowing
        resolved: str | bytes = value(command)
    elif isinstance(value, bytes):
        resolved = value
    else:
        resolved = value
    if isinstance(resolved, bytes):
        raw = resolved
    else:
        text = resolved
        if text.startswith((codec.OK_PREFIX, codec.ERROR_PREFIX)):
            raw = text.encode("ascii")
        else:
            raw = _ok(text)
    if not raw.endswith(codec.REPLY_TERMINATOR.encode("ascii")):
        raw += codec.REPLY_TERMINATOR.encode("ascii")
    return raw


class MockMount(MountClient):
    """Scriptable fake mount speaking the SynScan wire protocol."""

    def __init__(
        self,
        *,
        site: SiteConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        script: Mapping[str, ScriptValue] | None = None,
        version: str = "040700",
        ra_hours: float = 0.0,
        dec_deg: float = 0.0,
        tracking_rate_qas: int = 60,  # ~sidereal: 15.041 arcsec/s
        tracking_mode: int = 2,  # equatorial
        alignment_stars: int = 0,
        slewing: bool = False,
        fail_open: LinkError | None = None,
    ) -> None:
        super().__init__(site=site, clock=clock)
        self.script = dict(script or {})
        self.version = version
        self.ra_hours = ra_hours
        self.dec_deg = dec_deg
        self.tracking_rate_qas = tracking_rate_qas
        self.tracking_mode = tracking_mode
        self.alignment_stars = alignment_stars
        self.slewing = slewing
        self.fail_open = fail_open
        #: Raw command bytes sent by the client (``:GR#`` etc.).
        self.sent: list[bytes] = []
        #: Command bodies sent by the client (``GR`` etc.).
        self.commands: list[str] = []
        #: Raw reply bytes the mock produced.
        self.replies: list[bytes] = []
        self.connect_count = 0
        #: Site/timezone/date/time values pushed via the set commands.
        self.site_state: dict[str, str] = {}
        self._connected = False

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

    def send_raw(self, command: str) -> Reply:
        if not self._connected:
            raise NotConnectedError("mock mount is not connected")
        wire = codec.encode_command(command)
        self.sent.append(wire)
        self.commands.append(command)
        raw = self._reply_for(command)
        self.replies.append(raw)
        return codec.parse_reply(raw)

    def link_description(self) -> str:
        return "mock://mount"

    # -- scriptable reply dispatch ------------------------------------------

    def _reply_for(self, command: str) -> bytes:
        if command in self.script:
            return _normalize_reply(self.script[command], command)
        if command == codec.cmd_get_version():
            return _ok(self.version)
        if command == codec.cmd_get_ra():
            return _ok(codec.format_hms(self.ra_hours))
        if command == codec.cmd_get_dec():
            return _ok(codec.format_dms(self.dec_deg))
        if command == codec.cmd_get_tracking_rate():
            return _ok(f"{self.tracking_rate_qas:06X}")
        if command == codec.cmd_get_tracking_mode():
            return _ok(str(self.tracking_mode))
        if command == codec.cmd_get_alignment():
            return _ok(str(self.alignment_stars))
        if command == codec.cmd_is_slewing():
            return _ok("1" if self.slewing else "0")
        if command.startswith("W"):
            self.site_state["longitude"] = command[1:]
            return _ok("")
        if command.startswith("S") and len(command) > 1 and command[1] in "+-":
            self.site_state["latitude"] = command[1:]
            return _ok("")
        if command.startswith("T"):
            self.site_state["timezone"] = command[1:]
            return _ok("")
        if command.startswith("h"):
            self.site_state["date"] = command[1:]
            return _ok("")
        if command.startswith("s"):
            self.site_state["time"] = command[1:]
            return _ok("")
        return _error(0)  # unknown command
