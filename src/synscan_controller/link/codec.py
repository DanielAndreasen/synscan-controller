"""SynScan protocol codec: command encoding and reply parsing.

Wire format — the SynScan serial protocol as bridged by the SynScan WiFi
adapter (TCP :4030 primary, UDP :11880 fallback):

* Commands are ASCII, ``':'``-prefixed and ``'#'``-terminated, e.g.
  ``:GR#``.
* Replies are ``'#'``-terminated.  A success reply starts with ``'='``
  followed by a payload (``=12:34:56#``); an error reply starts with
  ``'!'`` followed by a hex error code (``!0#``).  A single read may
  carry several replies (multi-part), which :class:`ReplyReader` splits.

Angle conventions (SynScan ASCII command set): RA is ``HH:MM:SS``, Dec is
``sDD*MM'SS`` with ``s`` in ``+-``; site longitude/latitude are sent as
signed degrees*minutes (``W+012*34`` / ``S+55*41``).  The tracking rate
is a 6-digit hex value in quarter-arcseconds per second.  The firmware
version is 6 hex digits, one byte per decimal component (``042507`` is
version 4.37.7).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

CMD_PREFIX = ":"
REPLY_TERMINATOR = "#"
OK_PREFIX = "="
ERROR_PREFIX = "!"

#: Error codes used in ``!code#`` replies.
MOUNT_ERRORS = {
    0: "unknown command",
    1: "command length error",
    2: "motor not stopped",
    3: "invalid character",
    4: "not initialized",
    5: "driver sleeping",
    7: "PEC training is running",
    8: "no valid PEC data",
}

_HMS_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")
_DMS_RE = re.compile(r"^([+-])(\d{2,3})\*(\d{2})'(\d{2})$")
_HEX6_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


class ProtocolError(ValueError):
    """A command or reply violates the SynScan wire format."""


@dataclass(frozen=True)
class Reply:
    """One parsed ``'#'``-terminated reply."""

    ok: bool
    #: Payload between the ``=``/``!`` prefix and the ``#`` terminator.
    payload: str
    #: The raw reply bytes, including prefix and terminator.
    raw: bytes

    @property
    def error_code(self) -> int | None:
        if not self.ok:
            return int(self.payload, 16)
        return None


def describe_error(code: int | None) -> str:
    if code is None:
        return "unknown error"
    return MOUNT_ERRORS.get(code, "unknown error")


def encode_command(body: str) -> bytes:
    """Encode a command body (without delimiters) to wire bytes ``:body#``."""
    if not body:
        raise ProtocolError("empty command")
    if not body.isascii():
        raise ProtocolError(f"non-ASCII command: {body!r}")
    if CMD_PREFIX in body or REPLY_TERMINATOR in body:
        raise ProtocolError(f"command contains a delimiter: {body!r}")
    return f"{CMD_PREFIX}{body}{REPLY_TERMINATOR}".encode("ascii")


def parse_reply(raw: bytes) -> Reply:
    """Parse exactly one reply; it must be ``'#'``-terminated."""
    if not raw.endswith(REPLY_TERMINATOR.encode("ascii")):
        raise ProtocolError(f"reply not terminated with '#': {raw!r}")
    body = raw[:-1]
    if body.startswith(OK_PREFIX.encode("ascii")):
        return Reply(ok=True, payload=body[1:].decode("ascii"), raw=raw)
    if body.startswith(ERROR_PREFIX.encode("ascii")):
        return Reply(ok=False, payload=body[1:].decode("ascii"), raw=raw)
    raise ProtocolError(f"reply has no '='/'!' prefix: {raw!r}")


def parse_replies(raw: bytes) -> list[Reply]:
    """Parse all complete replies contained in ``raw``."""
    reader = ReplyReader()
    replies = reader.feed(raw)
    if reader.pending:
        raise ProtocolError(f"trailing bytes without '#': {reader.pending!r}")
    return replies


class ReplyReader:
    """Incremental reply parser: feed bytes, get back complete replies.

    Handles multi-part replies (several ``#``-terminated replies in one
    read) and replies split across reads.
    """

    def __init__(self) -> None:
        self._buf = b""

    @property
    def pending(self) -> bytes:
        """Bytes buffered so far that do not yet form a complete reply."""
        return self._buf

    def feed(self, data: bytes) -> list[Reply]:
        self._buf += data
        replies: list[Reply] = []
        while True:
            idx = self._buf.find(REPLY_TERMINATOR.encode("ascii"))
            if idx < 0:
                break
            raw, self._buf = self._buf[: idx + 1], self._buf[idx + 1 :]
            replies.append(parse_reply(raw))
        return replies


# ---------------------------------------------------------------------------
# Angle / time field parsers and formatters
# ---------------------------------------------------------------------------


def parse_hms(text: str) -> float:
    """Parse ``HH:MM:SS`` to hours (float)."""
    m = _HMS_RE.match(text)
    if not m:
        raise ProtocolError(f"bad RA/time field: {text!r}")
    hours, minutes, seconds = (int(g) for g in m.groups())
    if minutes >= 60 or seconds >= 60:
        raise ProtocolError(f"bad RA/time field: {text!r}")
    return hours + minutes / 60 + seconds / 3600


def parse_dms(text: str) -> float:
    """Parse ``sDD*MM'SS`` to signed degrees (float)."""
    m = _DMS_RE.match(text)
    if not m:
        raise ProtocolError(f"bad Dec/angle field: {text!r}")
    sign, degrees, minutes, seconds = m.groups()
    if int(minutes) >= 60 or int(seconds) >= 60:
        raise ProtocolError(f"bad Dec/angle field: {text!r}")
    value = int(degrees) + int(minutes) / 60 + int(seconds) / 3600
    return -value if sign == "-" else value


def format_hms(hours: float) -> str:
    """Format hours (float) as ``HH:MM:SS``."""
    if not 0 <= hours < 24:
        raise ProtocolError(f"RA out of range 0..24h: {hours}")
    total = round(hours * 3600)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_dms(degrees: float) -> str:
    """Format signed degrees (float) as ``sDD*MM'SS``."""
    sign = "+" if degrees >= 0 else "-"
    total = round(abs(degrees) * 3600)
    d, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{d:02d}*{m:02d}'{s:02d}"


def parse_tracking_rate(text: str) -> int:
    """Parse a 6-hex-digit tracking rate (quarter-arcsec/s) to int."""
    if not _HEX6_RE.match(text):
        raise ProtocolError(f"bad tracking rate: {text!r}")
    return int(text, 16)


def format_version(payload: str) -> str:
    """Format a 6-hex-digit version payload as ``major.minor.patch``."""
    if not _HEX6_RE.match(payload):
        raise ProtocolError(f"bad version reply: {payload!r}")
    parts = (int(payload[i : i + 2], 16) for i in (0, 2, 4))
    return ".".join(str(p) for p in parts)


# ---------------------------------------------------------------------------
# Command builders (command body without the ':'/'#' delimiters)
# ---------------------------------------------------------------------------


def cmd_get_version() -> str:
    return "e"


def cmd_get_ra() -> str:
    return "GR"


def cmd_get_dec() -> str:
    return "GD"


def cmd_get_tracking_rate() -> str:
    return "GT"


def cmd_get_tracking_mode() -> str:
    return "t"


def cmd_get_alignment() -> str:
    return "j"


def cmd_is_slewing() -> str:
    return "L"


def _deg_min(value: float) -> tuple[str, int, int]:
    sign = "+" if value >= 0 else "-"
    total = round(abs(value) * 60)
    degrees, minutes = divmod(total, 60)
    return sign, degrees, minutes


def cmd_set_longitude(longitude: float) -> str:
    """``W+ddd*mm#`` — east positive, west negative, degrees*minutes."""
    if not -180 <= longitude <= 180:
        raise ProtocolError(f"longitude out of range: {longitude}")
    sign, degrees, minutes = _deg_min(longitude)
    return f"W{sign}{degrees:03d}*{minutes:02d}"


def cmd_set_latitude(latitude: float) -> str:
    """``S+dd*mm#`` — north positive, south negative, degrees*minutes."""
    if not -90 <= latitude <= 90:
        raise ProtocolError(f"latitude out of range: {latitude}")
    sign, degrees, minutes = _deg_min(latitude)
    return f"S{sign}{degrees:02d}*{minutes:02d}"


def cmd_set_timezone(offset: timedelta) -> str:
    """``T+hh#`` or ``T+hh*mm#`` for fractional-hour zones (UTC offset)."""
    total_minutes = int(offset.total_seconds()) // 60
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    if minutes:
        return f"T{sign}{hours:02d}*{minutes:02d}"
    return f"T{sign}{hours:02d}"


def cmd_set_time(local: datetime) -> str:
    """``sHH*MM*SS#`` — local time of day."""
    return f"s{local.hour:02d}*{local.minute:02d}*{local.second:02d}"


def cmd_set_date(local: datetime) -> str:
    """``hMM/DD/YY#`` — local date."""
    return f"h{local.month:02d}/{local.day:02d}/{local.year % 100:02d}"
