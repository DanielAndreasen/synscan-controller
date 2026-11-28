"""Codec tests: framing, both protocol dialects (v3 hex / v4 ASCII),
field formats, and the official SSAP-F-160414V1-EN known-good vectors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from synscan_controller.link import codec
from synscan_controller.link.codec import Dialect, ProtocolError


class TestEncodeCommand:
    def test_prefixes_and_terminates(self):
        assert codec.encode_command("GR") == b":GR#"

    def test_full_command_with_args(self):
        assert codec.encode_command("W+012*34") == b":W+012*34#"

    def test_bytes_body_passthrough(self):
        # v3 binary :W body may contain any byte (even ':'/'#')
        body = bytes([ord("W"), 58, 35, 0, 12, 0, 0, 0])  # latDeg=58=':', latMin=35='#'
        assert codec.encode_command(body) == b":" + body + b"#"

    def test_empty_command_rejected(self):
        with pytest.raises(ProtocolError):
            codec.encode_command("")
        with pytest.raises(ProtocolError):
            codec.encode_command(b"")

    def test_delimiters_inside_str_body_rejected(self):
        with pytest.raises(ProtocolError):
            codec.encode_command("G:R")
        with pytest.raises(ProtocolError):
            codec.encode_command("G#R")

    def test_non_ascii_rejected(self):
        with pytest.raises(ProtocolError):
            codec.encode_command("Gé")


class TestParseReplyV4:
    def test_ok_reply(self):
        reply = codec.parse_reply(b"=12:34:56#", Dialect.V4)
        assert reply.ok
        assert reply.payload == "12:34:56"
        assert reply.error_code is None
        assert reply.raw == b"=12:34:56#"

    def test_empty_ok_reply(self):
        reply = codec.parse_reply(b"=#", Dialect.V4)
        assert reply.ok
        assert reply.payload == ""

    def test_error_reply(self):
        reply = codec.parse_reply(b"!0#", Dialect.V4)
        assert not reply.ok
        assert reply.error_code == 0
        assert reply.payload == "0"

    def test_unterminated_rejected(self):
        with pytest.raises(ProtocolError):
            codec.parse_reply(b"=12:34:56", Dialect.V4)

    def test_bare_reply_rejected_in_v4(self):
        with pytest.raises(ProtocolError):
            codec.parse_reply(b"12:34:56#", Dialect.V4)


class TestParseReplyV3:
    def test_bare_hex_version_reply(self):
        reply = codec.parse_reply(b"042507#", Dialect.V3)
        assert reply.ok
        assert reply.payload == "042507"
        assert reply.error_code is None

    def test_bare_ra_dec_reply(self):
        reply = codec.parse_reply(b"34AB,12CE#", Dialect.V3)
        assert reply.ok
        assert reply.payload == "34AB,12CE"

    def test_empty_ack_reply(self):
        # v3 set commands (e.g. :W/:H) reply just '#'
        reply = codec.parse_reply(b"#", Dialect.V3)
        assert reply.ok
        assert reply.payload == ""

    def test_raw_char_reply(self):
        reply = codec.parse_reply(b"\x02#", Dialect.V3)
        assert reply.ok
        assert reply.payload == "\x02"

    def test_binary_payload_decodes_latin1(self):
        reply = codec.parse_reply(b"\x00\x3d\xff#", Dialect.V3)
        assert reply.ok
        assert reply.payload == "\x00=ÿ"  # '=' is payload here, not a prefix

    def test_error_reply(self):
        reply = codec.parse_reply(b"!0#", Dialect.V3)
        assert not reply.ok
        assert reply.error_code == 0

    def test_unterminated_rejected(self):
        with pytest.raises(ProtocolError):
            codec.parse_reply(b"042507", Dialect.V3)


class TestErrorCodeGuard:
    def test_non_hex_error_code_raises_protocol_error(self):
        reply = codec.parse_reply(b"!ZZ#", Dialect.V4)
        assert not reply.ok
        with pytest.raises(ProtocolError, match="bad error code"):
            reply.error_code

    def test_signed_or_prefixed_codes_rejected(self):
        for raw in (b"!-1#", b"!0x1#", b"!#"):
            reply = codec.parse_reply(raw, Dialect.V4)
            with pytest.raises(ProtocolError):
                reply.error_code

    def test_valid_codes(self):
        assert codec.parse_reply(b"!0#", Dialect.V4).error_code == 0
        assert codec.parse_reply(b"!A#", Dialect.V4).error_code == 10
        assert codec.parse_reply(b"=1#", Dialect.V4).error_code is None


class TestSniffDialect:
    def test_equals_prefix_means_v4(self):
        assert codec.sniff_dialect(b"=042507#") is Dialect.V4

    def test_bare_hex_means_v3(self):
        assert codec.sniff_dialect(b"042507#") is Dialect.V3

    def test_error_reply_rejected(self):
        with pytest.raises(ProtocolError):
            codec.sniff_dialect(b"!0#")

    def test_unterminated_rejected(self):
        with pytest.raises(ProtocolError):
            codec.sniff_dialect(b"=042507")


class TestMultiPartReplies:
    def test_two_replies_in_one_buffer_v4(self):
        assert codec.parse_replies(b"=1#=2#", Dialect.V4) == [
            codec.parse_reply(b"=1#", Dialect.V4),
            codec.parse_reply(b"=2#", Dialect.V4),
        ]

    def test_two_replies_in_one_buffer_v3(self):
        replies = codec.parse_replies(b"042507#0#", Dialect.V3)
        assert [r.payload for r in replies] == ["042507", "0"]

    def test_reader_splits_across_feeds(self):
        reader = codec.ReplyReader(Dialect.V4)
        assert reader.feed(b"=12:3") == []
        assert reader.pending == b"=12:3"
        replies = reader.feed(b"4:56#!1#")
        assert [r.raw for r in replies] == [b"=12:34:56#", b"!1#"]
        assert reader.pending == b""

    def test_reader_v3_bare(self):
        reader = codec.ReplyReader(Dialect.V3)
        replies = reader.feed(b"042507#\x02#")
        assert [r.payload for r in replies] == ["042507", "\x02"]

    def test_trailing_partial_rejected_by_parse_replies(self):
        with pytest.raises(ProtocolError):
            codec.parse_replies(b"=1#=2", Dialect.V4)


class TestAngleFields:
    def test_parse_hms(self):
        assert codec.parse_hms("12:34:56") == pytest.approx(12 + 34 / 60 + 56 / 3600)
        assert codec.parse_hms("00:00:00") == 0.0

    def test_parse_hms_rejects_bad(self):
        for bad in ("1:34:56", "12:60:00", "12:34:60", "ab:cd:ef"):
            with pytest.raises(ProtocolError):
                codec.parse_hms(bad)

    def test_parse_dms_signed(self):
        assert codec.parse_dms("+45*12'30") == pytest.approx(45 + 12 / 60 + 30 / 3600)
        assert codec.parse_dms("-01*00'00") == pytest.approx(-1.0)

    def test_parse_dms_rejects_bad(self):
        for bad in ("45*12'30", "+45*60'00", "+4*12'30"):
            with pytest.raises(ProtocolError):
                codec.parse_dms(bad)

    def test_format_roundtrip(self):
        assert codec.format_hms(12.5) == "12:30:00"
        assert codec.format_dms(45.5) == "+45*30'00"
        assert codec.format_dms(-1.25) == "-01*15'00"
        assert codec.parse_hms(codec.format_hms(12.3456)) == pytest.approx(12.3456, abs=1e-4)
        assert codec.parse_dms(codec.format_dms(-33.75)) == pytest.approx(-33.75)

    def test_format_hms_range(self):
        with pytest.raises(ProtocolError):
            codec.format_hms(24.0)


class TestV3HexFields:
    def test_parse_ra_dec_official_example(self):
        # SSAP-F-160414V1-EN: "34AB,12CE" -> DEC 0x12CE = 4814/65536 rev = 26.44 deg
        ra_hours, dec_deg = codec.parse_ra_dec_hex("34AB,12CE")
        assert ra_hours == pytest.approx(0x34AB / 65536 * 24)
        assert dec_deg == pytest.approx(4814 / 65536 * 360)

    def test_dec_wraps_negative(self):
        # 0xED32 = 60722 -> 333.56 deg -> -26.44 deg
        _ra, dec = codec.parse_ra_dec_hex("0000,ED32")
        assert dec == pytest.approx(-(360 - 60722 / 65536 * 360))

    def test_parse_precise_official_example(self):
        # doc: precise "12AB0500,40000500": 24-bit 0x12AB05 = 1223429 -> 26.252 deg (azm),
        # 0x400005 -> 90 deg. For RA/Dec the same math applies (*24h / *360 with sign).
        ra_hours, dec_deg = codec.parse_ra_dec_hex_precise("12AB0500,40000500")
        assert ra_hours == pytest.approx(1223429 / 16777216 * 24)
        assert dec_deg == pytest.approx(4194309 / 16777216 * 360)  # ~90 deg

    def test_parse_rejects_bad(self):
        for bad in ("34AB", "34AB,12CE,00", "ZZZZ,12CE", ""):
            with pytest.raises(ProtocolError):
                codec.parse_ra_dec_hex(bad)
        with pytest.raises(ProtocolError):
            codec.parse_ra_dec_hex_precise("34AB,12CE")  # needs 8 hex digits

    def test_format_roundtrip(self):
        assert codec.parse_ra_dec_hex(codec.format_ra_dec_hex(12.5, -45.5)) == pytest.approx(
            (12.5, -45.5), abs=24 / 65536
        )
        assert (
            codec.parse_ra_dec_hex_precise(codec.format_ra_dec_hex_precise(1.25, 45.5))
            == pytest.approx((1.25, 45.5), abs=24 / 2**24)
        )

    def test_parse_raw_char(self):
        assert codec.parse_raw_char("\x02") == 2
        assert codec.parse_raw_char("\x00") == 0
        assert codec.parse_raw_char("3") == 3  # some firmwares send ASCII digits
        with pytest.raises(ProtocolError):
            codec.parse_raw_char("")
        with pytest.raises(ProtocolError):
            codec.parse_raw_char("12")


class TestV3BinaryCommands:
    def test_set_location_official_vector(self):
        # SSAP-F-160414V1-EN: 118°20'17"W, 33°50'41"N ->
        # "W" chr(33) chr(50) chr(41) chr(0) chr(118) chr(20) chr(17) chr(1)
        lat = 33 + 50 / 60 + 41 / 3600
        lon = -(118 + 20 / 60 + 17 / 3600)
        assert codec.cmd_set_location_v3(lat, lon) == bytes(
            [ord("W"), 33, 50, 41, 0, 118, 20, 17, 1]
        )

    def test_set_location_copenhagen_east_flag_is_zero(self):
        # Copenhagen 55.6761N, 12.5683E -> 55°40'34"N, 12°34'06"E; H byte 0 = EAST
        # (INDI issue #1160: E/W flag is the last byte, 0=E 1=W)
        body = codec.cmd_set_location_v3(55.6761, 12.5683)
        assert body == bytes([ord("W"), 55, 40, 34, 0, 12, 34, 6, 0])
        assert body[4] == 0  # N
        assert body[8] == 0  # EAST — west would be 1

    def test_set_location_west_flag_is_one(self):
        body = codec.cmd_set_location_v3(51.5, -2.0)  # ~2 deg W
        assert body[8] == 1
        assert body[4] == 0
        body_s = codec.cmd_set_location_v3(-33.87, 151.21)  # Sydney
        assert body_s[4] == 1  # S
        assert body_s[8] == 0  # E

    def test_set_time_official_vector(self):
        # SSAP-F-160414V1-EN: 15:26:00 on 2005-04-06, UTC-5 (256-5=251), DST on ->
        # "H" chr(15) chr(26) chr(0) chr(4) chr(6) chr(5) chr(251) chr(1)
        local = datetime(2005, 4, 6, 15, 26, 0, tzinfo=UTC)
        assert codec.cmd_set_time_v3(local, timedelta(hours=-5), dst=True) == bytes(
            [ord("H"), 15, 26, 0, 4, 6, 5, 251, 1]
        )

    def test_set_time_copenhagen(self):
        # 2025-07-15 12:00:00 local, UTC+2 (DST folded into the offset, dst=0)
        local = datetime(2025, 7, 15, 12, 0, 0, tzinfo=UTC)
        assert codec.cmd_set_time_v3(local, timedelta(hours=2)) == bytes(
            [ord("H"), 12, 0, 0, 7, 15, 25, 2, 0]
        )

    def test_out_of_range_rejected(self):
        with pytest.raises(ProtocolError):
            codec.cmd_set_location_v3(91, 0)
        with pytest.raises(ProtocolError):
            codec.cmd_set_location_v3(0, -181)
        with pytest.raises(ProtocolError):
            codec.cmd_set_time_v3(datetime(2025, 1, 1, tzinfo=UTC), timedelta(hours=15))


class TestV4Commands:
    def test_set_longitude_east_west(self):
        # v4 ASCII: explicit sign, east positive. Copenhagen 12.5683E -> W+012*34
        assert codec.cmd_set_longitude_v4(12.5683) == b"W+012*34"
        assert codec.cmd_set_longitude_v4(-70.6693) == b"W-070*40"
        assert codec.cmd_set_longitude_v4(0.0) == b"W+000*00"

    def test_set_latitude_north_south(self):
        assert codec.cmd_set_latitude_v4(55.6761) == b"S+55*41"
        assert codec.cmd_set_latitude_v4(-33.8688) == b"S-33*52"

    def test_minutes_carry(self):
        assert codec.cmd_set_latitude_v4(10.999) == b"S+11*00"

    def test_set_timezone(self):
        assert codec.cmd_set_timezone_v4(timedelta(hours=2)) == b"T+02"
        assert codec.cmd_set_timezone_v4(timedelta(hours=-5)) == b"T-05"
        assert codec.cmd_set_timezone_v4(timedelta(hours=5, minutes=30)) == b"T+05*30"
        assert codec.cmd_set_timezone_v4(timedelta(0)) == b"T+00"

    def test_set_time_and_date(self):
        local = datetime(2025, 11, 28, 13, 45, 30, tzinfo=UTC)
        assert codec.cmd_set_time_v4(local) == b"s13*45*30"
        assert codec.cmd_set_date_v4(local) == b"h11/28/25"

    def test_get_command_bodies(self):
        assert codec.CMD_VERSION == b"V"  # version is :V# in BOTH dialects
        assert codec.V3_CMD_RA_DEC == b"E"
        assert codec.V3_CMD_RA_DEC_PRECISE == b"e"  # v3-only; never reused as version
        assert codec.V4_CMD_RA == b"GR"
        assert codec.V4_CMD_DEC == b"GD"
        assert codec.V4_CMD_TRACKING_RATE == b"GT"
        assert codec.V4_CMD_TRACKING_MODE == b"t"
        assert codec.V4_CMD_ALIGNMENT == b"j"
        assert codec.V4_CMD_SLEWING == b"L"


class TestDialectObjects:
    def test_get_dialect(self):
        assert codec.get_dialect("v3").name is Dialect.V3
        assert codec.get_dialect("v4").name is Dialect.V4
        with pytest.raises(ProtocolError):
            codec.get_dialect("v5")

    def test_v4_read_queries(self):
        d = codec.get_dialect("v4")
        sent: list[bytes] = []

        def send(body: bytes) -> str:
            sent.append(body)
            return {
                b"V": "042507",
                b"GR": "12:30:00",
                b"GD": "+45*30'00",
                b"GT": "00003C",
                b"t": "2",
                b"j": "3",
                b"L": "1",
            }[body]

        assert d.read_version(send) == "4.37.7"
        assert d.read_ra_dec(send) == (12.5, 45.5)
        assert d.read_tracking_mode(send) == 2
        assert d.read_tracking_rate(send) == 0x3C
        assert d.read_alignment_stars(send) == 3
        assert d.read_slewing(send) is True

    def test_v3_read_queries(self):
        d = codec.get_dialect("v3")

        def send(body: bytes) -> str:
            return {
                b"V": "03390A",
                b"E": "8555,205A",
                b"t": "\x02",
                b"J": "\x01",
                b"L": "0",
            }[body]

        assert d.read_version(send) == "3.57.10"
        ra, dec = d.read_ra_dec(send)
        assert ra == pytest.approx(0x8555 / 65536 * 24)
        assert dec == pytest.approx(0x205A / 65536 * 360)
        assert d.read_tracking_mode(send) == 2
        assert d.read_tracking_rate(send) is None  # no rate query in v3
        assert d.read_alignment_stars(send) == 1
        assert d.read_slewing(send) is False

    @staticmethod
    def _recording_send(sent: list[bytes]) -> codec.Send:
        def send(body: bytes) -> str:
            sent.append(body)
            return ""

        return send

    def test_push_site_and_time_v4(self):
        d = codec.get_dialect("v4")
        sent: list[bytes] = []
        local = datetime(2025, 7, 15, 12, 0, 0, tzinfo=UTC)
        d.push_site_and_time(
            self._recording_send(sent), longitude=12.5683, latitude=55.6761,
            local=local, utc_offset=timedelta(hours=2), send_quiet=lambda b: None,
        )
        assert sent == [b"W+012*34", b"S+55*41", b"T+02", b"h07/15/25", b"s12*00*00"]

    def test_push_site_and_time_v3(self):
        d = codec.get_dialect("v3")
        sent: list[bytes] = []
        quiet: list[bytes] = []
        local = datetime(2025, 7, 15, 12, 0, 0, tzinfo=UTC)
        d.push_site_and_time(
            self._recording_send(sent), longitude=12.5683, latitude=55.6761,
            local=local, utc_offset=timedelta(hours=2), send_quiet=quiet.append,
        )
        # :W/:H go out fire-and-forget (older v3 firmware never acks them);
        # no blocking send happens at all
        assert quiet == [
            bytes([ord("W"), 55, 40, 34, 0, 12, 34, 6, 0]),
            bytes([ord("H"), 12, 0, 0, 7, 15, 25, 2, 0]),
        ]
        assert sent == []

    def test_dialect_parse_reply(self):
        assert codec.get_dialect("v4").parse_reply(b"=1#").payload == "1"
        assert codec.get_dialect("v3").parse_reply(b"1#").payload == "1"


class TestVersionAndRate:
    def test_format_version(self):
        assert codec.format_version("042507") == "4.37.7"
        assert codec.format_version("03390A") == "3.57.10"
        assert codec.format_version("040700") == "4.7.0"

    def test_format_version_binary_bytes(self):
        # older v3 firmware answers :V# with 3 raw binary bytes (seen live
        # on an EQ3 SynScan behind the WiFi adapter)
        assert codec.format_version("\x02\x06\n") == "2.6.10"

    def test_format_version_rejects_bad(self):
        with pytest.raises(ProtocolError):
            codec.format_version("XYZ")

    def test_tracking_rate_hex(self):
        assert codec.parse_tracking_rate("00003C") == 0x3C
        with pytest.raises(ProtocolError):
            codec.parse_tracking_rate("3C")


class TestErrorDescriptions:
    def test_known_codes(self):
        assert codec.describe_error(0) == "unknown command"
        assert codec.describe_error(4) == "not initialized"

    def test_unknown_code(self):
        assert codec.describe_error(99) == "unknown error"
        assert codec.describe_error(None) == "unknown error"


class TestGotoCommandBuilders:
    """Goto command builders per dialect.

    v3 (SSAP-F-160414V1-EN "GOTO precise RA/DEC"; INDI synscandriver.cpp
    ``snprintf(cmd, SYN_RES, "r%08X,%08X", n1, n2)``): a single
    ``:rXXXXXXXX,XXXXXXXX#`` command with 32-bit hex fractions of a
    revolution; negative Dec is wrapped by +360 deg (INDI: ``dec + 360``).

    v4 (ASCII dialect, NexStar-style command family that the v4-era
    firmware speaks): stage the target with ``:SrHH:MM:SS#`` and
    ``:Sd±DD*MM'SS#``, then slew to it with ``:MS#``.
    """

    def test_validate_ra_dec_accepts_boundaries(self):
        codec.validate_ra_dec(0.0, -90.0)
        codec.validate_ra_dec(24.0, 90.0)  # 24 h == 0 h, still in range
        codec.validate_ra_dec(12.5, 45.5)

    @pytest.mark.parametrize("ra", [-0.1, 24.1, float("nan"), float("inf")])
    def test_validate_ra_rejects_out_of_range(self, ra):
        with pytest.raises(ProtocolError, match="RA"):
            codec.validate_ra_dec(ra, 0.0)

    @pytest.mark.parametrize("dec", [-90.5, 90.5, float("nan"), float("inf")])
    def test_validate_dec_rejects_out_of_range(self, dec):
        with pytest.raises(ProtocolError, match="Dec"):
            codec.validate_ra_dec(0.0, dec)

    def test_cmd_goto_v3_exact_bytes(self):
        # 12 h = half a revolution = 0x80000000; Dec 0 deg = 0x00000000
        assert codec.cmd_goto_v3(12.0, 0.0) == b"r80000000,00000000"
        # 6 h = quarter revolution; Dec +90 deg = quarter revolution
        assert codec.cmd_goto_v3(6.0, 90.0) == b"r40000000,40000000"
        # negative Dec wraps by +360 deg: -90 deg -> 270 deg -> 0xC0000000
        assert codec.cmd_goto_v3(0.0, -90.0) == b"r00000000,C0000000"
        # 24 h wraps to 0 h
        assert codec.cmd_goto_v3(24.0, 0.0) == b"r00000000,00000000"

    def test_cmd_goto_v3_on_the_wire(self):
        assert codec.encode_command(codec.cmd_goto_v3(12.0, 0.0)) == b":r80000000,00000000#"

    def test_cmd_goto_v3_rejects_invalid_coordinates(self):
        with pytest.raises(ProtocolError):
            codec.cmd_goto_v3(25.0, 0.0)
        with pytest.raises(ProtocolError):
            codec.cmd_goto_v3(0.0, -91.0)

    def test_v4_target_setters_exact_bytes(self):
        assert codec.cmd_set_target_ra_v4(12.5) == b"Sr12:30:00"
        assert codec.cmd_set_target_ra_v4(24.0) == b"Sr00:00:00"  # 24 h == 0 h
        assert codec.cmd_set_target_dec_v4(45.5) == b"Sd+45*30'00"
        assert codec.cmd_set_target_dec_v4(-45.5) == b"Sd-45*30'00"
        assert codec.cmd_set_target_dec_v4(90.0) == b"Sd+90*00'00"

    def test_v4_target_setters_reject_invalid_coordinates(self):
        with pytest.raises(ProtocolError):
            codec.cmd_set_target_ra_v4(24.5)
        with pytest.raises(ProtocolError):
            codec.cmd_set_target_dec_v4(91.0)

    def test_v4_goto_command_letter(self):
        assert codec.V4_CMD_GOTO == b"MS"
        assert codec.encode_command(codec.V4_CMD_GOTO) == b":MS#"

    def test_dialect_goto_target_v3_sends_single_precise_command(self):
        sent: list[bytes] = []

        def record(body: bytes) -> str:
            sent.append(body)
            return ""

        codec.DIALECTS[Dialect.V3].goto_target(record, ra_hours=12.0, dec_deg=0.0)
        assert sent == [b"r80000000,00000000"]

    def test_dialect_goto_target_v4_stages_target_then_slews(self):
        sent: list[bytes] = []

        def record(body: bytes) -> str:
            sent.append(body)
            return ""

        codec.DIALECTS[Dialect.V4].goto_target(record, ra_hours=12.5, dec_deg=-45.5)
        assert sent == [b"Sr12:30:00", b"Sd-45*30'00", b"MS"]


class TestSlewCommandBuilders:
    """Directional slew (nudge) + stop command builders.

    v3 (SSAP-F-160414V1-EN v3.3 "Motor Control Commands"): the ``:P``
    motor passthrough, an 8-byte body ``P <mode> <axis> <dir> <b4..b7>``
    framed ``:P…#``; the mount acks with a bare ``#``.

    * mode 2 = fixed rate: ``P chr(2) chr(axis) chr(dir) chr(rate) chr(0)
      chr(0) chr(0)`` — rate index 1..9, **0 = stop**; dir 36 (0x24) =
      positive, 37 (0x25) = negative; axis 0x10 = Azm/RA, 0x11 = Alt/Dec.
    * mode 3 = variable rate in quarter-arcsec/s: ``P chr(3) chr(axis)
      chr(6|7) chr(hi) chr(lo) chr(0) chr(0)`` — 6 = positive, 7 = negative;
      rate = round(arcsec/s * 4) as 16-bit big-endian (official example:
      150 arcsec/s -> hi=0x02, lo=0x58).

    Direction mapping (equatorial, per INDI synscandriver.cpp
    ``!m_isAltAz``): N = Dec axis positive, S = Dec negative,
    W = RA axis positive, E = RA negative.

    Stop: ``:M#`` = "Cancel GOTO" (SSAP-F-160414V1-EN Misc table; INDI
    Abort sends ``M``) **plus** a rate-0 ``:P`` on each axis to halt manual
    slews (INDI legacy MOTION_STOP = ``P chr(2) chr(axis) chr(37) chr(0)…``).

    The v4 ASCII dialect accepts the same ``:P``/``:M`` command bytes (INDI
    synscandriver.cpp drives WiFi-attached v4 mounts exactly this way);
    only the reply framing differs (bare ``#`` in v3, ``=#`` in v4).
    """

    def test_direction_enum_axis_and_sign(self):
        assert codec.SlewDirection.NORTH.axis == 0x11
        assert codec.SlewDirection.SOUTH.axis == 0x11
        assert codec.SlewDirection.EAST.axis == 0x10
        assert codec.SlewDirection.WEST.axis == 0x10
        assert codec.SlewDirection.NORTH.positive
        assert not codec.SlewDirection.SOUTH.positive
        assert not codec.SlewDirection.EAST.positive
        assert codec.SlewDirection.WEST.positive

    def test_coerce_slew_direction_accepts_case_insensitive(self):
        assert codec.coerce_slew_direction("N") is codec.SlewDirection.NORTH
        assert codec.coerce_slew_direction("s") is codec.SlewDirection.SOUTH
        assert codec.coerce_slew_direction(" e ") is codec.SlewDirection.EAST
        assert codec.coerce_slew_direction(codec.SlewDirection.WEST) is codec.SlewDirection.WEST

    def test_coerce_slew_direction_rejects_bad_input(self):
        for bad in ("X", "", "NE", "up", None):
            with pytest.raises(ProtocolError, match="direction"):
                codec.coerce_slew_direction(bad)

    def test_cmd_slew_variable_pinned_bytes_all_directions(self):
        # 150 arcsec/s -> 600 quarter-arcsec/s = 0x0258 (official PDF example)
        assert codec.cmd_slew_variable("N", 150.0) == b"P\x03\x11\x06\x02\x58\x00\x00"
        assert codec.cmd_slew_variable("S", 150.0) == b"P\x03\x11\x07\x02\x58\x00\x00"
        assert codec.cmd_slew_variable("W", 150.0) == b"P\x03\x10\x06\x02\x58\x00\x00"
        assert codec.cmd_slew_variable("E", 150.0) == b"P\x03\x10\x07\x02\x58\x00\x00"
        # 15.041 arcsec/s (sidereal) -> 60.164 -> round 60 = 0x003C
        assert codec.cmd_slew_variable("E", 15.041) == b"P\x03\x10\x07\x00\x3c\x00\x00"

    def test_cmd_slew_variable_on_the_wire(self):
        assert (
            codec.encode_command(codec.cmd_slew_variable("N", 150.0))
            == b":P\x03\x11\x06\x02\x58\x00\x00#"
        )

    @pytest.mark.parametrize("rate", [0.0, -1.0, float("nan"), float("inf"), 16384.0, 1e9])
    def test_cmd_slew_variable_rejects_bad_rates(self, rate):
        with pytest.raises(ProtocolError, match="rate"):
            codec.cmd_slew_variable("N", rate)

    def test_cmd_slew_variable_accepts_max_protocol_rate(self):
        # 16383.75 arcsec/s -> 65535 quarter-arcsec/s = 0xFFFF
        assert codec.cmd_slew_variable("N", 16383.75) == b"P\x03\x11\x06\xff\xff\x00\x00"

    def test_cmd_slew_fixed_pinned_bytes(self):
        assert codec.cmd_slew_fixed("N", 6) == b"P\x02\x11\x24\x06\x00\x00\x00"
        assert codec.cmd_slew_fixed("S", 9) == b"P\x02\x11\x25\x09\x00\x00\x00"
        assert codec.cmd_slew_fixed("W", 1) == b"P\x02\x10\x24\x01\x00\x00\x00"
        assert codec.cmd_slew_fixed("E", 3) == b"P\x02\x10\x25\x03\x00\x00\x00"

    @pytest.mark.parametrize("rate", [0, 10, -1, 2.5, "6", True])
    def test_cmd_slew_fixed_rejects_bad_rate_index(self, rate):
        with pytest.raises(ProtocolError, match="rate"):
            codec.cmd_slew_fixed("N", rate)

    def test_cmd_stop_axis_pinned_bytes(self):
        # rate-0 fixed passthrough, dir byte 0x25 (37) as in INDI legacy MOTION_STOP
        assert codec.cmd_stop_axis(codec.AXIS_RA_AZM) == b"P\x02\x10\x25\x00\x00\x00\x00"
        assert codec.cmd_stop_axis(codec.AXIS_DEC_ALT) == b"P\x02\x11\x25\x00\x00\x00\x00"
        with pytest.raises(ProtocolError, match="axis"):
            codec.cmd_stop_axis(0x99)

    def test_abort_letter(self):
        assert codec.CMD_ABORT_SLEW == b"M"
        assert codec.encode_command(codec.CMD_ABORT_SLEW) == b":M#"

    def test_decode_passthrough_direction_roundtrip(self):
        for d in codec.SlewDirection:
            body_fixed = codec.cmd_slew_fixed(d, 5)
            body_var = codec.cmd_slew_variable(d, 100.0)
            assert codec.decode_passthrough_direction(body_fixed[2], body_fixed[3]) is d
            assert codec.decode_passthrough_direction(body_var[2], body_var[3]) is d

    @pytest.mark.parametrize("dialect", [Dialect.V3, Dialect.V4])
    def test_dialect_start_slew_sends_variable_passthrough(self, dialect):
        sent: list[bytes] = []

        def record(body: bytes) -> str:
            sent.append(body)
            return ""

        codec.DIALECTS[dialect].start_slew(record, direction="N", rate_arcsec_per_sec=150.0)
        assert sent == [b"P\x03\x11\x06\x02\x58\x00\x00"]

    @pytest.mark.parametrize("dialect", [Dialect.V3, Dialect.V4])
    def test_dialect_stop_motion_aborts_then_stops_both_axes(self, dialect):
        sent: list[bytes] = []

        def record(body: bytes) -> str:
            sent.append(body)
            return ""

        codec.DIALECTS[dialect].stop_motion(record)
        assert sent == [
            b"M",  # :M# Cancel GOTO / abort slew
            b"P\x02\x10\x25\x00\x00\x00\x00",  # stop RA/Azm axis
            b"P\x02\x11\x25\x00\x00\x00\x00",  # stop Dec/Alt axis
        ]
