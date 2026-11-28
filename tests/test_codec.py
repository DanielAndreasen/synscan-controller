"""Codec tests: command encoding, reply parsing, field formats."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from synscan_controller.link import codec
from synscan_controller.link.codec import ProtocolError


class TestEncodeCommand:
    def test_prefixes_and_terminates(self):
        assert codec.encode_command("GR") == b":GR#"

    def test_full_command_with_args(self):
        assert codec.encode_command("W+012*34") == b":W+012*34#"

    def test_empty_command_rejected(self):
        with pytest.raises(ProtocolError):
            codec.encode_command("")

    def test_delimiters_inside_body_rejected(self):
        with pytest.raises(ProtocolError):
            codec.encode_command("G:R")
        with pytest.raises(ProtocolError):
            codec.encode_command("G#R")

    def test_non_ascii_rejected(self):
        with pytest.raises(ProtocolError):
            codec.encode_command("G\u00e9")


class TestParseReply:
    def test_ok_reply(self):
        reply = codec.parse_reply(b"=12:34:56#")
        assert reply.ok
        assert reply.payload == "12:34:56"
        assert reply.error_code is None
        assert reply.raw == b"=12:34:56#"

    def test_empty_ok_reply(self):
        reply = codec.parse_reply(b"=#")
        assert reply.ok
        assert reply.payload == ""

    def test_error_reply(self):
        reply = codec.parse_reply(b"!0#")
        assert not reply.ok
        assert reply.error_code == 0
        assert reply.payload == "0"

    def test_unterminated_rejected(self):
        with pytest.raises(ProtocolError):
            codec.parse_reply(b"=12:34:56")

    def test_missing_prefix_rejected(self):
        with pytest.raises(ProtocolError):
            codec.parse_reply(b"12:34:56#")


class TestMultiPartReplies:
    def test_two_replies_in_one_buffer(self):
        assert codec.parse_replies(b"=1#=2#") == [
            codec.parse_reply(b"=1#"),
            codec.parse_reply(b"=2#"),
        ]

    def test_reader_splits_across_feeds(self):
        reader = codec.ReplyReader()
        assert reader.feed(b"=12:3") == []
        assert reader.pending == b"=12:3"
        replies = reader.feed(b"4:56#!1#")
        assert [r.raw for r in replies] == [b"=12:34:56#", b"!1#"]
        assert reader.pending == b""

    def test_trailing_partial_rejected_by_parse_replies(self):
        with pytest.raises(ProtocolError):
            codec.parse_replies(b"=1#=2")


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
        assert codec.parse_hms(codec.format_hms(23.9999)) == pytest.approx(23.9999, abs=1e-4)
        assert codec.parse_dms(codec.format_dms(-33.75)) == pytest.approx(-33.75)

    def test_format_hms_range(self):
        with pytest.raises(ProtocolError):
            codec.format_hms(24.0)


class TestVersionAndRate:
    def test_format_version(self):
        assert codec.format_version("042507") == "4.37.7"
        assert codec.format_version("040700") == "4.7.0"

    def test_format_version_rejects_bad(self):
        with pytest.raises(ProtocolError):
            codec.format_version("XYZ")

    def test_tracking_rate_hex(self):
        assert codec.parse_tracking_rate("00003C") == 0x3C
        with pytest.raises(ProtocolError):
            codec.parse_tracking_rate("3C")


class TestSiteTimeCommands:
    def test_set_longitude_east_west(self):
        assert codec.cmd_set_longitude(12.5683) == "W+012*34"
        assert codec.cmd_set_longitude(-70.6693) == "W-070*40"
        assert codec.cmd_set_longitude(0.0) == "W+000*00"

    def test_set_latitude_north_south(self):
        assert codec.cmd_set_latitude(55.6761) == "S+55*41"
        assert codec.cmd_set_latitude(-33.8688) == "S-33*52"

    def test_out_of_range_rejected(self):
        with pytest.raises(ProtocolError):
            codec.cmd_set_longitude(181)
        with pytest.raises(ProtocolError):
            codec.cmd_set_latitude(-91)

    def test_minutes_carry(self):
        assert codec.cmd_set_latitude(10.999) == "S+11*00"

    def test_set_timezone(self):
        assert codec.cmd_set_timezone(timedelta(hours=2)) == "T+02"
        assert codec.cmd_set_timezone(timedelta(hours=-5)) == "T-05"
        assert codec.cmd_set_timezone(timedelta(hours=5, minutes=30)) == "T+05*30"
        assert codec.cmd_set_timezone(timedelta(0)) == "T+00"

    def test_set_time_and_date(self):
        local = datetime(2025, 11, 28, 13, 45, 30, tzinfo=UTC)
        assert codec.cmd_set_time(local) == "s13*45*30"
        assert codec.cmd_set_date(local) == "h11/28/25"

    def test_get_commands(self):
        assert codec.cmd_get_version() == "e"
        assert codec.cmd_get_ra() == "GR"
        assert codec.cmd_get_dec() == "GD"
        assert codec.cmd_get_tracking_rate() == "GT"
        assert codec.cmd_get_tracking_mode() == "t"
        assert codec.cmd_get_alignment() == "j"
        assert codec.cmd_is_slewing() == "L"


class TestErrorDescriptions:
    def test_known_codes(self):
        assert codec.describe_error(0) == "unknown command"
        assert codec.describe_error(4) == "not initialized"

    def test_unknown_code(self):
        assert codec.describe_error(99) == "unknown error"
        assert codec.describe_error(None) == "unknown error"
