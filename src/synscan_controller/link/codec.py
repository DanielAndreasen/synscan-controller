"""SynScan protocol codec: command encoding, reply parsing, two dialects.

Sky-Watcher mounts speak one of two serial protocol dialects, depending on
firmware generation (the SynScan WiFi adapter bridges TCP :4030 / UDP
:11880 to the mount's handset port, so the mount speaks whichever dialect
its firmware implements):

* **v3 "hex" dialect** — Sky-Watcher Application Notes SSAP-F-160414V1-EN
  ("SynScan Serial Communication Protocol Version 3.3"; SynScan V3
  firmware 3.38+ / V4 firmware 4.38.06+).  Replies are *bare* payloads
  terminated by ``#`` (``042507#``, ``34AB,12CE#``, ``0#``), position is
  hex fractions of a revolution (``:E#``/``:e#``), tracking mode and
  alignment are single raw chars (``:t#``/``:J#``), location/time are
  set with *binary* 8-byte commands (``:W``/``:H``), goto is the precise
  ``:rXXXXXXXX,XXXXXXXX#`` and sync the precise ``:sXXXXXXXX,XXXXXXXX#``.
* **v4 "ASCII" dialect** — the WiFi-adapter-era command set.  Replies are
  ``=``-prefixed (``=12:34:56#``), position is ASCII (``:GR#``/``:GD#``),
  location/time are ASCII setters (``:W``/``:S``/``:T``/``:h``/``:s``),
  goto is ``:Sr…#`` + ``:Sd…#`` + ``:MS#`` and sync ``:Sr…#`` + ``:Sd…#``
  + ``:CM#`` (reply ``=0#``).

Both dialects frame commands as ``:body#`` and use ``!code#`` error
replies.  The dialect is auto-detected at connect time from the shape of
the ``:V#`` reply (``=``-prefixed ⇒ v4, bare hex ⇒ v3); see
:func:`sniff_dialect`.  Note ``:e#`` means *precise RA/Dec* in v3 and is
never reused for another purpose (version is ``:V#`` in both dialects).

Directional slews (nudge) and stop share one command family in both
dialects (SSAP-F-160414V1-EN; INDI synscandriver.cpp): the ``:P`` motor
passthrough (``:P chr(2|3) chr(axis) chr(dir) …#`` — fixed handset rate
or variable quarter-arcsec/s rate) and ``:M#`` (Cancel GOTO / abort),
plus rate-0 ``:P`` per axis to stop manual slews — see
:func:`cmd_slew_variable`, :func:`cmd_slew_fixed`, :func:`cmd_stop_axis`.

Tracking and parking: set tracking mode is ``:T chr(mode)#`` in both
dialects (SSAP-F-160414V1-EN; INDI synscandriver.cpp drives v4 mounts the
same way) — see :func:`cmd_set_tracking_mode`.  The v4 dialect additionally
has a tracking-rate query ``:GT#`` (6-hex quarter-arcsec/s) and a set
``:GTxxxxxx#`` (assumption, see :func:`cmd_set_tracking_rate_v4`); the v3
protocol has no tracking-rate command.  Neither dialect has a park command,
so ``park`` follows INDI synscandriverlegacy.cpp Park(): ``:T chr(0)#`` +
``:b00000000,40000000#`` (Az/Alt home goto) — see :meth:`ProtocolDialect.park`.

Angle conventions — v4 ASCII: RA ``HH:MM:SS``, Dec ``sDD*MM'SS``, site
longitude ``W±ddd*mm`` (east positive), latitude ``S±dd*mm``.  v3 binary
``:W``: ``W`` + latD latM latS N/S(0=N,1=S) lonD lonM lonS E/W(**0=E**,1=W)
— latitude first, and the E/W flag byte is 0 for EAST, 1 for WEST
(see INDI issue #1160).  v3 ``:H``: ``H`` + hour min sec month day
year-2000 GMT-offset(negative as 256−zone) DST-flag.
"""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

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
_ERROR_CODE_RE = re.compile(r"^[0-9A-Fa-f]{1,2}$")
_HEX_PAIR_RE = re.compile(r"^([0-9A-Fa-f]+),([0-9A-Fa-f]+)$")


class ProtocolError(ValueError):
    """A command or reply violates the SynScan wire format."""


class Dialect(Enum):
    """The two SynScan protocol dialects (firmware generations)."""

    V3 = "v3"  # hex dialect, SSAP-F-160414V1-EN
    V4 = "v4"  # ASCII dialect ('='-prefixed replies)


# ---------------------------------------------------------------------------
# Command / reply framing
# ---------------------------------------------------------------------------


def coerce_command_body(command: bytes | str) -> bytes:
    """Validate a command body (without ``:``/``#``) and return it as bytes.

    ``str`` bodies must be ASCII and free of the ``:``/``#`` delimiters;
    ``bytes`` bodies (e.g. the v3 binary ``W``/``H`` commands) pass through
    unchanged — the binary payload may legitimately contain any byte.
    """
    if isinstance(command, str):
        if not command:
            raise ProtocolError("empty command")
        if not command.isascii():
            raise ProtocolError(f"non-ASCII command: {command!r}")
        if CMD_PREFIX in command or REPLY_TERMINATOR in command:
            raise ProtocolError(f"command contains a delimiter: {command!r}")
        return command.encode("ascii")
    if not command:
        raise ProtocolError("empty command")
    return bytes(command)


def encode_command(body: bytes | str) -> bytes:
    """Encode a command body to wire bytes ``:body#``."""
    return f"{CMD_PREFIX}".encode("ascii") + coerce_command_body(body) + REPLY_TERMINATOR.encode("ascii")


@dataclass(frozen=True)
class Reply:
    """One parsed ``'#'``-terminated reply."""

    ok: bool
    #: Payload between the ``=``/``!`` prefix (v4) or the start (v3 bare
    #: replies) and the ``#`` terminator.  v3 binary replies decode
    #: losslessly via latin-1.
    payload: str
    #: The raw reply bytes, including prefix and terminator.
    raw: bytes

    @property
    def error_code(self) -> int | None:
        """Hex error code of a ``!code#`` reply; None for ok replies.

        Raises :class:`ProtocolError` (not ``ValueError``) if the payload
        is not a hex code, e.g. ``!ZZ#``.
        """
        if self.ok:
            return None
        if not _ERROR_CODE_RE.fullmatch(self.payload):
            raise ProtocolError(f"bad error code in reply: {self.raw!r}")
        return int(self.payload, 16)


def describe_error(code: int | None) -> str:
    if code is None:
        return "unknown error"
    return MOUNT_ERRORS.get(code, "unknown error")


def parse_reply(raw: bytes, dialect: Dialect) -> Reply:
    """Parse exactly one ``'#'``-terminated reply in the given dialect.

    * both dialects: ``!code#`` is an error reply;
    * v4: success replies must be ``=payload#`` (a bare payload is a
      protocol error);
    * v3: success replies are bare ``payload#`` (no ``=`` prefix; may be
      binary, decoded latin-1).
    """
    if not raw.endswith(REPLY_TERMINATOR.encode("ascii")):
        raise ProtocolError(f"reply not terminated with '#': {raw!r}")
    body = raw[:-1]
    if body.startswith(ERROR_PREFIX.encode("ascii")):
        return Reply(ok=False, payload=body[1:].decode("ascii", errors="replace"), raw=raw)
    if dialect is Dialect.V4:
        if not body.startswith(OK_PREFIX.encode("ascii")):
            raise ProtocolError(f"v4 reply must start with '=' or '!': {raw!r}")
        try:
            payload = body[1:].decode("ascii")
        except UnicodeDecodeError as e:
            raise ProtocolError(f"non-ASCII payload in v4 reply: {raw!r}") from e
        return Reply(ok=True, payload=payload, raw=raw)
    # v3: bare payload
    return Reply(ok=True, payload=body.decode("latin-1"), raw=raw)


def sniff_dialect(raw: bytes) -> Dialect:
    """Detect the dialect from a raw ``:V#`` reply.

    ``=``-prefixed reply ⇒ v4 (ASCII) dialect; bare hex payload ⇒ v3
    (hex) dialect.  Raises :class:`ProtocolError` on malformed replies.
    """
    if not raw.endswith(REPLY_TERMINATOR.encode("ascii")):
        raise ProtocolError(f"reply not terminated with '#': {raw!r}")
    body = raw[:-1]
    if body.startswith(OK_PREFIX.encode("ascii")):
        return Dialect.V4
    if body.startswith(ERROR_PREFIX.encode("ascii")):
        raise ProtocolError(f"mount answered :V# with an error reply: {raw!r}")
    return Dialect.V3


def parse_replies(raw: bytes, dialect: Dialect) -> list[Reply]:
    """Parse all complete replies contained in ``raw``."""
    reader = ReplyReader(dialect)
    replies = reader.feed(raw)
    if reader.pending:
        raise ProtocolError(f"trailing bytes without '#': {reader.pending!r}")
    return replies


class ReplyReader:
    """Incremental reply parser: feed bytes, get back complete replies.

    Handles multi-part replies (several ``#``-terminated replies in one
    read) and replies split across reads.  Parsing follows ``dialect``.
    """

    def __init__(self, dialect: Dialect = Dialect.V4) -> None:
        self.dialect = dialect
        self._buf = b""

    @property
    def pending(self) -> bytes:
        """Bytes buffered so far that do not yet form a complete reply."""
        return self._buf

    def feed(self, data: bytes) -> list[Reply]:
        self._buf += data
        replies: list[Reply] = []
        terminator = REPLY_TERMINATOR.encode("ascii")
        while True:
            idx = self._buf.find(terminator)
            if idx < 0:
                break
            raw, self._buf = self._buf[: idx + 1], self._buf[idx + 1 :]
            replies.append(parse_reply(raw, self.dialect))
        return replies


# ---------------------------------------------------------------------------
# Angle / time / version field parsers and formatters (ASCII formats, v4)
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


def format_tracking_rate(qas: int) -> str:
    """Format a tracking rate in quarter-arcsec/s as 6 hex digits."""
    return f"{validate_tracking_rate_qas(qas):06X}"


def parse_azm_alt_hex(payload: str) -> tuple[float, float]:
    """Parse a ``:b#``/``:z#`` payload ``XXXXXXXX,XXXXXXXX`` → (azm_deg, alt_deg).

    Both are 32-bit hex fractions of a revolution (~0.08″ per unit);
    alt > 180° wraps to negative.
    """
    m = _HEX_PAIR_RE.match(payload)
    if not m or len(m.group(1)) != 8 or len(m.group(2)) != 8:
        raise ProtocolError(f"bad Az/Alt reply: {payload!r}")
    azm_deg = int(m.group(1), 16) / 2**32 * 360
    alt_deg = int(m.group(2), 16) / 2**32 * 360
    if alt_deg > 180:
        alt_deg -= 360
    return azm_deg, alt_deg


def format_version(payload: str) -> str:
    """Format a version payload as ``major.minor.patch``.

    v3 mounts answer ``:V#`` with 6 ASCII hex digits (e.g. ``042507`` →
    ``4.37.7``); older firmware seen live on an EQ3 SynScan behind the
    WiFi adapter answers with 3 raw binary bytes instead
    (``\\x02\\x06\\n`` → ``2.6.10``).  A 3-byte payload counts as binary
    only when it contains a non-printable byte, so ASCII junk like
    ``XYZ`` is still rejected.
    """
    if _HEX6_RE.match(payload):
        parts = (int(payload[i : i + 2], 16) for i in (0, 2, 4))
        return ".".join(str(p) for p in parts)
    raw = payload.encode("latin-1")
    if len(raw) == 3 and any(not 0x20 <= b <= 0x7E for b in raw):
        return ".".join(str(b) for b in raw)
    raise ProtocolError(f"bad version reply: {payload!r}")


# ---------------------------------------------------------------------------
# v3 (hex dialect) field parsers/formatters
# ---------------------------------------------------------------------------


def parse_ra_dec_hex(payload: str) -> tuple[float, float]:
    """Parse a v3 ``:E#`` payload ``34AB,12CE`` → (ra_hours, dec_deg).

    Both are 16-bit hex fractions of a revolution (1/65536 rev ≈ 19.8″
    per unit); Dec > 180° wraps to negative.
    """
    m = _HEX_PAIR_RE.match(payload)
    if not m:
        raise ProtocolError(f"bad v3 RA/Dec reply: {payload!r}")
    ra_hours = int(m.group(1), 16) / 65536 * 24
    dec_deg = int(m.group(2), 16) / 65536 * 360
    if dec_deg > 180:
        dec_deg -= 360
    return ra_hours, dec_deg


def parse_ra_dec_hex_precise(payload: str) -> tuple[float, float]:
    """Parse a v3 ``:e#`` payload ``34AB0500,12CE0500`` (32-bit hex; the
    upper 24 bits carry the angle, ~0.08″ per unit)."""
    m = _HEX_PAIR_RE.match(payload)
    if not m or len(m.group(1)) != 8 or len(m.group(2)) != 8:
        raise ProtocolError(f"bad v3 precise RA/Dec reply: {payload!r}")
    ra_hours = int(m.group(1), 16) / 2**32 * 24
    dec_deg = int(m.group(2), 16) / 2**32 * 360
    if dec_deg > 180:
        dec_deg -= 360
    return ra_hours, dec_deg


def format_ra_dec_hex(ra_hours: float, dec_deg: float) -> str:
    """Format (ra_hours, dec_deg) as a v3 ``:E#`` payload ``34AB,12CE``."""
    ra = round(ra_hours / 24 * 65536) % 65536
    dec = round(dec_deg / 360 * 65536) % 65536
    return f"{ra:04X},{dec:04X}"


def format_ra_dec_hex_precise(ra_hours: float, dec_deg: float) -> str:
    """Format (ra_hours, dec_deg) as a v3 ``:e#`` payload (32-bit hex)."""
    ra = round(ra_hours / 24 * 2**32) % 2**32
    dec = round(dec_deg / 360 * 2**32) % 2**32
    return f"{ra:08X},{dec:08X}"


# ---------------------------------------------------------------------------
# Goto (slew to equatorial coordinates): validation + command builders
# ---------------------------------------------------------------------------


def validate_ra(ra_hours: float) -> None:
    """Validate a right ascension in hours: finite, within 0..24 (24 h == 0 h)."""
    if not math.isfinite(ra_hours):
        raise ProtocolError(f"RA must be a finite number of hours, got {ra_hours!r}")
    if not 0 <= ra_hours <= 24:
        raise ProtocolError(f"RA out of range 0..24 h: {ra_hours}")


def validate_dec(dec_deg: float) -> None:
    """Validate a declination in degrees: finite, within -90..+90."""
    if not math.isfinite(dec_deg):
        raise ProtocolError(f"Dec must be a finite number of degrees, got {dec_deg!r}")
    if not -90 <= dec_deg <= 90:
        raise ProtocolError(f"Dec out of range -90..+90 deg: {dec_deg}")


def validate_ra_dec(ra_hours: float, dec_deg: float) -> None:
    """Validate an equatorial target: RA in hours (0..24), Dec in degrees (-90..+90)."""
    validate_ra(ra_hours)
    validate_dec(dec_deg)


def cmd_goto_v3(ra_hours: float, dec_deg: float) -> bytes:
    """v3 precise GOTO command body ``rXXXXXXXX,XXXXXXXX#``.

    SSAP-F-160414V1-EN "GOTO precise RA/DEC" (the mount answers with a
    bare ``#``); INDI synscandriver.cpp sends ``r%08X,%08X`` with
    ``n1 = ra*15/360*0x100000000`` and Dec wrapped by +360 deg when
    negative — exactly what :func:`format_ra_dec_hex_precise` produces.
    """
    validate_ra_dec(ra_hours, dec_deg)
    return b"r" + format_ra_dec_hex_precise(ra_hours, dec_deg).encode("ascii")


def cmd_sync_v3(ra_hours: float, dec_deg: float) -> bytes:
    """v3 precise SYNC command body ``sXXXXXXXX,XXXXXXXX#``.

    SSAP-F-160414V1-EN "Sync Commands": *Sync precise RA/DEC* uses the
    identical payload format as the precise GOTO (``:r…#``) —
    ``s%08X,%08X`` — and the mount acks with a bare ``#``.  (The standard
    16-bit variant is ``:S34AB,12CE#``; we use the precise one to mirror
    :func:`cmd_goto_v3`.)
    """
    validate_ra_dec(ra_hours, dec_deg)
    return b"s" + format_ra_dec_hex_precise(ra_hours, dec_deg).encode("ascii")


def cmd_set_target_ra_v4(ra_hours: float) -> bytes:
    """v4 ASCII ``SrHH:MM:SS#`` body — stage the target RA of a goto."""
    validate_ra(ra_hours)
    return b"Sr" + format_hms(ra_hours % 24).encode("ascii")


def cmd_set_target_dec_v4(dec_deg: float) -> bytes:
    """v4 ASCII ``Sd±DD*MM'SS#`` body — stage the target Dec of a goto."""
    validate_dec(dec_deg)
    return b"Sd" + format_dms(dec_deg).encode("ascii")


def parse_raw_char(payload: str) -> int:
    """Parse a v3 raw-char reply (``:t#``/``:J#``): ``chr(value)``.

    Some firmwares send an ASCII digit instead; both are accepted.
    """
    if len(payload) == 1:
        if payload.isdigit():
            return int(payload)
        return ord(payload)
    raise ProtocolError(f"bad raw-char reply: {payload!r}")


def _dms_bytes(value_deg: float) -> tuple[int, int, int]:
    total = round(abs(value_deg) * 3600)
    d, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return d, m, s


def cmd_set_location_v3(latitude: float, longitude: float) -> bytes:
    """v3 binary ``:W`` command body (``W`` + 8 bytes), per SSAP-F-160414V1-EN.

    Layout ABCDEFGH = latDeg, latMin, latSec, D (0=N, 1=S), lonDeg, lonMin,
    lonSec, H (**0=E, 1=W**) — latitude first, E/W flag last.  Official
    example: 118°20'17″W, 33°50'41″N →
    ``W chr(33) chr(50) chr(41) chr(0) chr(118) chr(20) chr(17) chr(1)``.
    """
    if not -90 <= latitude <= 90:
        raise ProtocolError(f"latitude out of range: {latitude}")
    if not -180 <= longitude <= 180:
        raise ProtocolError(f"longitude out of range: {longitude}")
    lat_d, lat_m, lat_s = _dms_bytes(latitude)
    lon_d, lon_m, lon_s = _dms_bytes(longitude)
    return bytes(
        [
            ord("W"),
            lat_d,
            lat_m,
            lat_s,
            1 if latitude < 0 else 0,  # D: 0=N, 1=S
            lon_d,
            lon_m,
            lon_s,
            1 if longitude < 0 else 0,  # H: 0=E, 1=W
        ]
    )


def cmd_set_time_v3(local: datetime, utc_offset: timedelta, dst: bool = False) -> bytes:
    """v3 binary ``:H`` command body (``H`` + 8 bytes), per SSAP-F-160414V1-EN.

    Layout QRSTUVWX = hour, min, sec, month, day, year-2000, GMT offset in
    whole hours (negative as 256−zone), DST flag (1=daylight savings).
    Official example: 15:26:00 on 2005-04-06 at UTC−5 with DST →
    ``H chr(15) chr(26) chr(0) chr(4) chr(6) chr(5) chr(251) chr(1)``.

    We push the *actual* UTC offset (DST already folded in, like INDI's
    synscandriver) and DST=0.  The offset byte is whole hours; fractional
    zones are truncated toward zero.
    """
    offset_hours = int(utc_offset.total_seconds() / 3600)
    if not -12 <= offset_hours <= 14:
        raise ProtocolError(f"UTC offset out of range: {utc_offset}")
    if offset_hours < 0:
        offset_hours += 256
    return bytes(
        [
            ord("H"),
            local.hour,
            local.minute,
            local.second,
            local.month,
            local.day,
            local.year % 100,
            offset_hours,
            1 if dst else 0,
        ]
    )


# ---------------------------------------------------------------------------
# v4 (ASCII dialect) site/time command builders
# ---------------------------------------------------------------------------


def _deg_min(value: float) -> tuple[str, int, int]:
    sign = "+" if value >= 0 else "-"
    total = round(abs(value) * 60)
    degrees, minutes = divmod(total, 60)
    return sign, degrees, minutes


def cmd_set_longitude_v4(longitude: float) -> bytes:
    """v4 ASCII ``W±ddd*mm#`` body — east positive, west negative."""
    if not -180 <= longitude <= 180:
        raise ProtocolError(f"longitude out of range: {longitude}")
    sign, degrees, minutes = _deg_min(longitude)
    return f"W{sign}{degrees:03d}*{minutes:02d}".encode("ascii")


def cmd_set_latitude_v4(latitude: float) -> bytes:
    """v4 ASCII ``S±dd*mm#`` body — north positive, south negative."""
    if not -90 <= latitude <= 90:
        raise ProtocolError(f"latitude out of range: {latitude}")
    sign, degrees, minutes = _deg_min(latitude)
    return f"S{sign}{degrees:02d}*{minutes:02d}".encode("ascii")


def cmd_set_timezone_v4(offset: timedelta) -> bytes:
    """v4 ASCII ``T±hh#`` / ``T±hh*mm#`` body (UTC offset)."""
    total_minutes = int(offset.total_seconds()) // 60
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    if minutes:
        return f"T{sign}{hours:02d}*{minutes:02d}".encode("ascii")
    return f"T{sign}{hours:02d}".encode("ascii")


def cmd_set_date_v4(local: datetime) -> bytes:
    """v4 ASCII ``hMM/DD/YY#`` body — local date."""
    return f"h{local.month:02d}/{local.day:02d}/{local.year % 100:02d}".encode("ascii")


def cmd_set_time_v4(local: datetime) -> bytes:
    """v4 ASCII ``sHH*MM*SS#`` body — local time of day."""
    return f"s{local.hour:02d}*{local.minute:02d}*{local.second:02d}".encode("ascii")


# ---------------------------------------------------------------------------
# Directional slew (nudge) + stop: the :P motor passthrough and :M abort
# ---------------------------------------------------------------------------

#: Motor axis bytes of the ``:P`` passthrough (SSAP-F-160414V1-EN).
AXIS_RA_AZM = 0x10  # azimuth / RA axis
AXIS_DEC_ALT = 0x11  # altitude / Dec axis

#: ``:P…#`` motor passthrough — 8-byte body ``P <mode> <axis> <dir> <b4..b7>``.
#: Mode 2 = fixed handset rate (rate index 1..9, **0 = stop**), mode 3 =
#: variable rate in quarter-arcsec/s (16-bit big-endian in b4..b5).  The
#: mount acks with a bare ``#`` (v3) / ``=#`` (v4).  Both dialects accept
#: these bytes (INDI synscandriver.cpp drives WiFi-attached mounts this way).
CMD_MOTOR_PASSTHROUGH = b"P"

#: ``:M#`` — "Cancel GOTO" (SSAP-F-160414V1-EN Misc commands); INDI's
#: Abort() sends ``M``.  Aborts any in-progress slew/goto in both dialects.
CMD_ABORT_SLEW = b"M"

# Direction bytes inside the :P body: fixed mode uses 36 (0x24) = positive /
# 37 (0x25) = negative; variable mode uses 6 = positive / 7 = negative.
MOTOR_DIR_FIXED_POS = 0x24
MOTOR_DIR_FIXED_NEG = 0x25
MOTOR_DIR_VAR_POS = 0x06
MOTOR_DIR_VAR_NEG = 0x07

#: Highest variable slew rate the 16-bit quarter-arcsec/s field can carry.
MAX_SLEW_RATE_ARCSEC_PER_SEC = 0xFFFF / 4  # 16383.75 arcsec/s


class SlewDirection(Enum):
    """Cardinal nudge directions.

    Axis/sign mapping is the *equatorial* one from INDI synscandriver.cpp
    (``!m_isAltAz``): N = Dec axis positive, S = Dec negative, W = RA axis
    positive, E = RA negative.
    """

    NORTH = "N"
    SOUTH = "S"
    EAST = "E"
    WEST = "W"

    @property
    def axis(self) -> int:
        """Motor axis byte: Dec/Alt (0x11) for N/S, RA/Azm (0x10) for E/W."""
        return AXIS_DEC_ALT if self in (SlewDirection.NORTH, SlewDirection.SOUTH) else AXIS_RA_AZM

    @property
    def positive(self) -> bool:
        """Sign of the slew: N and W are positive (equatorial mapping)."""
        return self in (SlewDirection.NORTH, SlewDirection.WEST)


def coerce_slew_direction(value: object) -> SlewDirection:
    """Coerce user input (``"N"``/``"s"``/…, case-insensitive) to a SlewDirection."""
    if isinstance(value, SlewDirection):
        return value
    if isinstance(value, str):
        try:
            return SlewDirection(value.strip().upper())
        except ValueError:
            pass
    raise ProtocolError(f"invalid nudge direction {value!r}: use one of N, S, E, W")


def decode_passthrough_direction(axis: int, dir_byte: int) -> SlewDirection:
    """Inverse of the SlewDirection axis/sign mapping: decode the axis and
    direction bytes of a ``:P`` body back to a :class:`SlewDirection`."""
    positive = dir_byte in (MOTOR_DIR_FIXED_POS, MOTOR_DIR_VAR_POS)
    for direction in SlewDirection:
        if direction.axis == axis and direction.positive == positive:
            return direction
    raise ProtocolError(f"unknown motor axis/direction bytes: {axis:#x}, {dir_byte:#x}")


def validate_slew_rate(rate_arcsec_per_sec: float) -> int:
    """Validate a slew rate in arcsec/s; return it in quarter-arcsec/s.

    The variable-rate ``:P`` field is 16-bit quarter-arcsec/s, so the rate
    must be positive and at most 16383.75 arcsec/s.
    """
    if not isinstance(rate_arcsec_per_sec, (int, float)) or isinstance(rate_arcsec_per_sec, bool):
        raise ProtocolError(f"slew rate must be a number of arcsec/s, got {rate_arcsec_per_sec!r}")
    if not math.isfinite(rate_arcsec_per_sec) or rate_arcsec_per_sec <= 0:
        raise ProtocolError(
            f"slew rate must be a positive finite arcsec/s value, got {rate_arcsec_per_sec!r}"
        )
    qas = round(rate_arcsec_per_sec * 4)
    if not 1 <= qas <= 0xFFFF:
        raise ProtocolError(
            f"slew rate {rate_arcsec_per_sec} arcsec/s out of range "
            f"(max {MAX_SLEW_RATE_ARCSEC_PER_SEC} arcsec/s)"
        )
    return qas


def cmd_slew_fixed(direction: SlewDirection | str, rate_index: int) -> bytes:
    """Fixed-rate ``:P`` body ``P chr(2) chr(axis) chr(dir) chr(rate) 0 0 0``.

    ``rate_index`` is the handset rate 1..9 (0 would mean stop — use
    :func:`cmd_stop_axis` for that).  SSAP-F-160414V1-EN "Set fixed
    slewing rate"; INDI synscandriver.cpp slewFixedRate().
    """
    d = coerce_slew_direction(direction)
    if not isinstance(rate_index, int) or isinstance(rate_index, bool) or not 1 <= rate_index <= 9:
        raise ProtocolError(f"fixed slew rate index must be an int 1..9, got {rate_index!r}")
    dir_byte = MOTOR_DIR_FIXED_POS if d.positive else MOTOR_DIR_FIXED_NEG
    return bytes([ord("P"), 2, d.axis, dir_byte, rate_index, 0, 0, 0])


def cmd_slew_variable(direction: SlewDirection | str, arcsec_per_sec: float) -> bytes:
    """Variable-rate ``:P`` body ``P chr(3) chr(axis) chr(6|7) chr(hi) chr(lo) 0 0``.

    The rate is ``round(arcsec_per_sec * 4)`` quarter-arcsec/s, 16-bit
    big-endian.  Official SSAP-F-160414V1-EN example: 150 arcsec/s ->
    hi=0x02, lo=0x58.  INDI synscandriver.cpp slewVariableRate().
    """
    d = coerce_slew_direction(direction)
    qas = validate_slew_rate(arcsec_per_sec)
    dir_byte = MOTOR_DIR_VAR_POS if d.positive else MOTOR_DIR_VAR_NEG
    return bytes([ord("P"), 3, d.axis, dir_byte, (qas >> 8) & 0xFF, qas & 0xFF, 0, 0])


def cmd_stop_axis(axis: int) -> bytes:
    """Rate-0 ``:P`` body stopping one motor axis (rate 0 = stop).

    ``P chr(2) chr(axis) chr(37) chr(0) chr(0) chr(0) chr(0)`` — exactly
    INDI synscandriverlegacy.cpp's MOTION_STOP.  The direction byte is
    irrelevant at rate 0; 37 (0x25) is what INDI sends.
    """
    if axis not in (AXIS_RA_AZM, AXIS_DEC_ALT):
        raise ProtocolError(f"unknown motor axis {axis:#x}: expected 0x10 (RA/Azm) or 0x11 (Dec/Alt)")
    return bytes([ord("P"), 2, axis, MOTOR_DIR_FIXED_NEG, 0, 0, 0, 0])


# ---------------------------------------------------------------------------
# Tracking mode / tracking rate / park commands
# ---------------------------------------------------------------------------

#: ``:T chr(mode)#`` — Set Tracking Mode (SSAP-F-160414V1-EN "Tracking
#: Commands": ``"T" & chr(mode)``, ack ``#``).  INDI synscandriver.cpp
#: SetTrackMode/SetTrackEnabled send the same raw byte to WiFi-attached v4
#: mounts (ack ``=#``); in v4 the raw mode byte 0..3 is distinguishable from
#: the ``:T±hh#`` timezone setter, whose second byte is a sign.
CMD_SET_TRACKING_MODE = b"T"

#: Tracking modes of the ``:t#``/``:T`` commands (SSAP-F-160414V1-EN):
#: 0 = off, 1 = Alt/Az, 2 = Equatorial, 3 = PEC.
TRACKING_MODE_OFF = 0

#: Named tracking rates in arcsec/s (the handset rates; issue #7).
#: The wire unit is quarter-arcsec/s (``rate * 4``, per SSAP-F-160414V1-EN),
#: so sidereal (15.041) and solar (15.000) both quantize to 60 = 0x00003C,
#: while lunar (14.685) quantizes to 59 = 0x00003B.
TRACKING_RATES_ARCSEC_PER_SEC = {"sidereal": 15.041, "lunar": 14.685, "solar": 15.0}

#: ``:bXXXXXXXX,XXXXXXXX#`` — GOTO Az/Alt, 32-bit hex fractions of a
#: revolution (INDI synscandriver.cpp GotoAzAlt: ``b%08X,%08X``).
CMD_GOTO_AZM_ALT = b"b"

#: Park position: Az 0° (north), Alt 90° (pole) — exactly the
#: ``b00000000,40000000`` vector INDI synscandriverlegacy.cpp Park() sends.
PARK_AZM_DEG = 0.0
PARK_ALT_DEG = 90.0


def cmd_set_tracking_mode(mode: int) -> bytes:
    """Set-tracking-mode body ``T chr(mode)`` (mode 0..3, see
    SSAP-F-160414V1-EN "Tracking Commands"; INDI synscandriver.cpp
    SetTrackMode sends the same raw byte to v4 mounts too)."""
    if not isinstance(mode, int) or isinstance(mode, bool) or not 0 <= mode <= 3:
        raise ProtocolError(f"tracking mode must be an int 0..3, got {mode!r}")
    return CMD_SET_TRACKING_MODE + bytes([mode])


def validate_tracking_rate_qas(qas: int) -> int:
    """Validate a tracking rate in quarter-arcsec/s (16-bit field)."""
    if not isinstance(qas, int) or isinstance(qas, bool) or not 1 <= qas <= 0xFFFF:
        raise ProtocolError(
            f"tracking rate must be an int 1..65535 quarter-arcsec/s, got {qas!r}"
        )
    return qas


def tracking_rate_qas(name: str) -> int:
    """Named tracking rate (``sidereal``/``lunar``/``solar``) → quarter-arcsec/s."""
    key = name.strip().lower() if isinstance(name, str) else ""
    if key not in TRACKING_RATES_ARCSEC_PER_SEC:
        names = ", ".join(sorted(TRACKING_RATES_ARCSEC_PER_SEC))
        raise ProtocolError(f"unknown tracking rate {name!r}: use one of {names}")
    return validate_tracking_rate_qas(round(TRACKING_RATES_ARCSEC_PER_SEC[key] * 4))


def cmd_set_tracking_rate_v4(qas: int) -> bytes:
    """v4 ASCII set-tracking-rate body ``GTxxxxxx`` (6-hex quarter-arcsec/s).

    ASSUMPTION (see docs/wiki/decisions.md): no official source pins a v4
    *set* letter for the tracking rate — SSAP-F-160414V1-EN (v3) has no
    tracking-rate command at all and INDI implements only the ``:GT#``
    query.  We extend the ``GT`` query verb with a 6-hex payload, following
    the v3 get/set letter-sharing pattern (``:t#`` query / ``:T…#`` set);
    the mount acks ``=#``.
    """
    return V4_CMD_TRACKING_RATE + format_tracking_rate(qas).encode("ascii")


def cmd_goto_azm_alt(azm_deg: float, alt_deg: float) -> bytes:
    """Az/Alt goto body ``bXXXXXXXX,XXXXXXXX#`` (32-bit hex fractions of a
    revolution) — INDI synscandriver.cpp GotoAzAlt: ``b%08X,%08X``."""
    if not isinstance(azm_deg, (int, float)) or not 0 <= azm_deg <= 360:
        raise ProtocolError(f"azimuth out of range 0..360 deg: {azm_deg!r}")
    if not isinstance(alt_deg, (int, float)) or not -90 <= alt_deg <= 90:
        raise ProtocolError(f"altitude out of range -90..+90 deg: {alt_deg!r}")
    azm = round(azm_deg / 360 * 2**32) % 2**32
    alt = round(alt_deg / 360 * 2**32) % 2**32
    return CMD_GOTO_AZM_ALT + f"{azm:08X},{alt:08X}".encode("ascii")


def cmd_park_position() -> bytes:
    """Goto the park/home position (Az 0°, Alt 90°): ``b00000000,40000000``,
    the exact vector INDI synscandriverlegacy.cpp Park() sends."""
    return cmd_goto_azm_alt(PARK_AZM_DEG, PARK_ALT_DEG)


# ---------------------------------------------------------------------------
# Dialect objects: command set + reply interpretation per dialect
# ---------------------------------------------------------------------------

#: send a command body (bytes, no delimiters), get back the ok payload str.
Send = Callable[[bytes], str]

#: send a command body (bytes, no delimiters) without waiting for a reply.
SendQuiet = Callable[[bytes], None]

CMD_VERSION = b"V"  # version query, both dialects

V3_CMD_RA_DEC = b"E"
V3_CMD_RA_DEC_PRECISE = b"e"  # v3 only: precise RA/Dec — never reused
V3_CMD_TRACKING_MODE = b"t"
V3_CMD_ALIGNMENT = b"J"
V3_CMD_SLEWING = b"L"
V3_CMD_SET_LOCATION = b"W"
V3_CMD_SET_TIME = b"H"
V3_CMD_GOTO_PRECISE = b"r"  # GOTO precise RA/DEC: r<ra 8 hex>,<dec 8 hex>
V3_CMD_SYNC_PRECISE = b"s"  # Sync precise RA/DEC: s<ra 8 hex>,<dec 8 hex>

V4_CMD_RA = b"GR"
V4_CMD_DEC = b"GD"
V4_CMD_TRACKING_RATE = b"GT"
V4_CMD_TRACKING_MODE = b"t"
V4_CMD_ALIGNMENT = b"j"
V4_CMD_SLEWING = b"L"
V4_CMD_SET_TARGET_RA = b"Sr"  # stage goto target RA: SrHH:MM:SS
V4_CMD_SET_TARGET_DEC = b"Sd"  # stage goto target Dec: Sd±DD*MM'SS
V4_CMD_GOTO = b"MS"  # slew to the staged :Sr/:Sd target
V4_CMD_SYNC = b"CM"  # sync to the staged :Sr/:Sd target; reply =0# on success


class ProtocolDialect(ABC):
    """Command set and reply interpretation for one SynScan dialect."""

    name: Dialect

    def parse_reply(self, raw: bytes) -> Reply:
        return parse_reply(raw, self.name)

    def cmd_get_version(self) -> bytes:
        return CMD_VERSION

    @abstractmethod
    def read_version(self, send: Send) -> str: ...

    @abstractmethod
    def read_ra_dec(self, send: Send) -> tuple[float, float]: ...

    @abstractmethod
    def read_tracking_mode(self, send: Send) -> int: ...

    @abstractmethod
    def read_tracking_rate(self, send: Send) -> int | None: ...

    @abstractmethod
    def read_alignment_stars(self, send: Send) -> int: ...

    @abstractmethod
    def read_slewing(self, send: Send) -> bool: ...

    @abstractmethod
    def goto_target(self, send: Send, *, ra_hours: float, dec_deg: float) -> None: ...

    @abstractmethod
    def sync_target(self, send: Send, *, ra_hours: float, dec_deg: float) -> None: ...

    @abstractmethod
    def push_site_and_time(
        self,
        send: Send,
        *,
        longitude: float,
        latitude: float,
        local: datetime,
        utc_offset: timedelta,
        send_quiet: SendQuiet,
    ) -> None: ...

    def start_slew(
        self, send: Send, *, direction: SlewDirection | str, rate_arcsec_per_sec: float
    ) -> None:
        """Start a directional slew (nudge) at ``rate_arcsec_per_sec``.

        Both dialects use the same motor-passthrough command — ``:P`` with
        a variable (quarter-arcsec/s) rate, per SSAP-F-160414V1-EN (v3) and
        INDI synscandriver.cpp, which drives WiFi-attached v4 mounts with
        the same bytes.  Only the ack framing differs (bare ``#`` in v3,
        ``=#`` in v4).  The slew runs until stopped (:meth:`stop_motion`),
        a goto, or another nudge.
        """
        send(cmd_slew_variable(direction, rate_arcsec_per_sec))

    def stop_motion(self, send: Send) -> None:
        """Immediately halt all motion, in both dialects.

        Sends ``:M#`` (Cancel GOTO / abort slew — SSAP-F-160414V1-EN Misc;
        INDI Abort) followed by a rate-0 ``:P`` on *each* motor axis, which
        stops any manual passthrough slew (rate 0 = stop).
        """
        send(CMD_ABORT_SLEW)
        send(cmd_stop_axis(AXIS_RA_AZM))
        send(cmd_stop_axis(AXIS_DEC_ALT))

    def set_tracking_mode(self, send: Send, mode: int) -> None:
        """Set the tracking mode in BOTH dialects: ``:T chr(mode)#``.

        SSAP-F-160414V1-EN "Tracking Commands" (``"T" & chr(mode)``, bare
        ``#`` ack); INDI synscandriver.cpp SetTrackMode/SetTrackEnabled send
        the same raw byte to WiFi-attached v4 mounts (ack ``=#``) — in v4
        the raw mode byte 0..3 is distinguishable from the ``:T±hh#``
        timezone setter by its non-sign second byte.
        """
        send(cmd_set_tracking_mode(mode))

    def set_tracking_rate(self, send: Send, qas: int) -> None:
        """Set the tracking rate (quarter-arcsec/s).  Only v4 has a rate
        command — the v3 protocol has no tracking-rate set (only ``:t#`` /
        ``:T…#``), so the base (v3) implementation raises and sends nothing.
        """
        raise ProtocolError(
            "the v3 protocol has no tracking-rate command "
            "(SSAP-F-160414V1-EN defines only :t#/:T…#; :GT# is a v4-only query)"
        )

    def park(self, send: Send) -> None:
        """Park the mount: stop tracking, then slew to the home position.

        Neither dialect has a dedicated park command (SSAP-F-160414V1-EN
        has none — ``:p#`` is the pier-side query), so we follow INDI
        synscandriverlegacy.cpp Park(): ``:T chr(0)#`` then
        ``:b00000000,40000000#`` (Az 0°, Alt 90°).  The same
        ``b%08X,%08X`` Az/Alt goto is what INDI synscandriver.cpp
        GotoAzAlt() uses on v4 WiFi mounts, so these bytes work in both
        dialects (ack ``#`` v3 / ``=#`` v4).
        """
        send(cmd_set_tracking_mode(TRACKING_MODE_OFF))
        send(cmd_park_position())

    def unpark(self, send: Send, mode: int) -> None:
        """Unpark: re-enable tracking at ``mode`` (INDI UnPark() =
        SetTrackMode + SetTrackEnabled → ``:T chr(mode)#``)."""
        send(cmd_set_tracking_mode(mode))


class V3Dialect(ProtocolDialect):
    """v3 hex dialect (SSAP-F-160414V1-EN): bare replies, hex angles,
    raw-char status, binary :W/:H site+time commands."""

    name = Dialect.V3

    def read_version(self, send: Send) -> str:
        return format_version(send(CMD_VERSION))

    def read_ra_dec(self, send: Send) -> tuple[float, float]:
        return parse_ra_dec_hex(send(V3_CMD_RA_DEC))

    def read_tracking_mode(self, send: Send) -> int:
        return parse_raw_char(send(V3_CMD_TRACKING_MODE))

    def read_tracking_rate(self, send: Send) -> int | None:
        return None  # the v3 protocol has no tracking-rate query

    def read_alignment_stars(self, send: Send) -> int:
        return parse_raw_char(send(V3_CMD_ALIGNMENT))  # 0/1 in v3

    def read_slewing(self, send: Send) -> bool:
        return send(V3_CMD_SLEWING) == "1"

    def goto_target(self, send: Send, *, ra_hours: float, dec_deg: float) -> None:
        # one precise GOTO command; the mount acks with a bare '#'
        send(cmd_goto_v3(ra_hours, dec_deg))

    def sync_target(self, send: Send, *, ra_hours: float, dec_deg: float) -> None:
        # one precise SYNC command (:s<ra>,<dec>); the mount acks with a bare '#'
        send(cmd_sync_v3(ra_hours, dec_deg))

    def push_site_and_time(
        self,
        send: Send,
        *,
        longitude: float,
        latitude: float,
        local: datetime,
        utc_offset: timedelta,
        send_quiet: SendQuiet,
    ) -> None:
        # Older v3 firmware (seen live on an EQ3 SynScan behind the WiFi
        # adapter) applies :W/:H but never sends an ack for them, so send
        # them fire-and-forget; send_quiet drains the ack on firmware that
        # does send one.
        send_quiet(cmd_set_location_v3(latitude, longitude))
        send_quiet(cmd_set_time_v3(local, utc_offset))


class V4Dialect(ProtocolDialect):
    """v4 ASCII dialect: '='-prefixed replies, ASCII angles and setters."""

    name = Dialect.V4

    def read_version(self, send: Send) -> str:
        return format_version(send(CMD_VERSION))

    def read_ra_dec(self, send: Send) -> tuple[float, float]:
        return parse_hms(send(V4_CMD_RA)), parse_dms(send(V4_CMD_DEC))

    def read_tracking_mode(self, send: Send) -> int:
        return int(send(V4_CMD_TRACKING_MODE))

    def read_tracking_rate(self, send: Send) -> int | None:
        return parse_tracking_rate(send(V4_CMD_TRACKING_RATE))

    def set_tracking_rate(self, send: Send, qas: int) -> None:
        # v4 only: :GTxxxxxx# (6-hex quarter-arcsec/s), ack '=#'
        # — the set letter is a documented assumption, see
        # :func:`cmd_set_tracking_rate_v4` and docs/wiki/decisions.md.
        send(cmd_set_tracking_rate_v4(qas))

    def read_alignment_stars(self, send: Send) -> int:
        return int(send(V4_CMD_ALIGNMENT))

    def read_slewing(self, send: Send) -> bool:
        return send(V4_CMD_SLEWING) == "1"

    def goto_target(self, send: Send, *, ra_hours: float, dec_deg: float) -> None:
        # stage the target, then slew to it: :SrHH:MM:SS# :Sd±DD*MM'SS# :MS#
        send(cmd_set_target_ra_v4(ra_hours))
        send(cmd_set_target_dec_v4(dec_deg))
        send(V4_CMD_GOTO)

    def sync_target(self, send: Send, *, ra_hours: float, dec_deg: float) -> None:
        # stage the target, then sync to it: :SrHH:MM:SS# :Sd±DD*MM'SS# :CM#
        # (SynScan App Protocol; :CM# replies =0# on success, e.g. =1# if refused)
        send(cmd_set_target_ra_v4(ra_hours))
        send(cmd_set_target_dec_v4(dec_deg))
        payload = send(V4_CMD_SYNC)
        if payload not in ("", "0"):
            raise ProtocolError(f"mount refused sync (:CM# replied ={payload}#)")

    def push_site_and_time(
        self,
        send: Send,
        *,
        longitude: float,
        latitude: float,
        local: datetime,
        utc_offset: timedelta,
        send_quiet: SendQuiet,
    ) -> None:
        send(cmd_set_longitude_v4(longitude))
        send(cmd_set_latitude_v4(latitude))
        send(cmd_set_timezone_v4(utc_offset))
        send(cmd_set_date_v4(local))
        send(cmd_set_time_v4(local))


DIALECTS: dict[Dialect, ProtocolDialect] = {Dialect.V3: V3Dialect(), Dialect.V4: V4Dialect()}

#: Client-side protocol setting: "auto" detects, "v3"/"v4" force a dialect.
PROTOCOL_SETTINGS = ("auto", "v3", "v4")


def get_dialect(name: str) -> ProtocolDialect:
    """Return the dialect for a forced protocol name (``"v3"``/``"v4"``)."""
    try:
        return DIALECTS[Dialect(name)]
    except (KeyError, ValueError) as e:
        raise ProtocolError(f"unknown protocol dialect: {name!r}") from e
