"""MockMount tests: it must emulate both firmware dialects, record the exact
wire bytes the client sends, and support scripted replies."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from synscan_controller.config import SiteConfig
from synscan_controller.link import codec
from synscan_controller.link.client import MountClient
from synscan_controller.link.errors import MountError, NotConnectedError
from synscan_controller.link.mock_mount import MockMount

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")
# 2025-07-15 12:00 UTC == 14:00 local in Copenhagen (CEST, UTC+2)
CLOCK = lambda: datetime(2025, 7, 15, 12, 0, 0, tzinfo=UTC)  # noqa: E731

# v3 binary :W body for Copenhagen: 55d40'34"N, 12d34'06"E (E flag = 0)
CPH_LOCATION = bytes([0x57, 55, 40, 34, 0, 12, 34, 6, 0])
# v3 binary :H body for 14:00:00 local, 2025-07-15, UTC+2 (DST folded in, dst=0)
CPH_TIME = bytes([0x48, 14, 0, 0, 7, 15, 25, 2, 0])


class TestV4Firmware:
    def test_autodetect_sends_version_first(self):
        mount = MockMount(site=SITE, clock=CLOCK, firmware="v4", version="042507")
        mount.connect()
        assert mount.commands[0] == b"V"
        assert mount.sent[0] == b":V#"
        assert mount.replies[0] == b"=042507#"
        assert mount.dialect_name == "v4"

    def test_site_time_pushed_as_ascii_wire_bytes(self):
        mount = MockMount(site=SITE, clock=CLOCK, firmware="v4")
        mount.connect()
        assert mount.sent[1:6] == [
            b":W+012*34#",  # Copenhagen longitude, east positive
            b":S+55*41#",
            b":T+02#",
            b":h07/15/25#",
            b":s14*00*00#",
        ]
        assert mount.site_state["longitude"] == "+012*34"
        assert mount.site_state["latitude"] == "+55*41"
        assert mount.site_state["timezone"] == "+02"
        assert mount.site_state["date"] == "07/15/25"
        assert mount.site_state["time"] == "14*00*00"

    def test_queries_get_equals_prefixed_replies(self):
        mount = MockMount(
            firmware="v4",
            version="042507",
            ra_hours=12.5,
            dec_deg=45.5,
            tracking_mode=2,
            alignment_stars=3,
            slewing=False,
            tracking_rate_qas=0x3C,
        )
        mount.connect()
        assert mount.send(b"GR") == "12:30:00"
        assert mount.send(b"GD") == "+45*30'00"
        assert mount.send(b"t") == "2"
        assert mount.send(b"j") == "3"
        assert mount.send(b"L") == "0"
        assert mount.send(b"GT") == "00003C"
        assert mount.get_version() == "4.37.7"

    def test_scripted_reply_full_raw(self):
        mount = MockMount(firmware="v4", script={b"GR": b"=23:59:59#"})
        mount.connect()
        assert mount.send(b"GR") == "23:59:59"

    def test_scripted_reply_bare_payload_framed_per_firmware(self):
        mount = MockMount(firmware="v4", script={b"GR": "23:59:59"})  # -> '=...#'
        mount.connect()
        assert mount.send(b"GR") == "23:59:59"
        assert mount.replies[-1] == b"=23:59:59#"

    def test_unknown_command_gets_error_reply(self):
        mount = MockMount(firmware="v4")
        mount.connect()
        with pytest.raises(MountError) as excinfo:
            mount.send(b"Z")
        assert excinfo.value.code == 0


class TestV3Firmware:
    def test_autodetect_gets_bare_hex_reply(self):
        mount = MockMount(site=SITE, clock=CLOCK, firmware="v3", version="03390A")
        mount.connect()
        assert mount.commands[0] == b"V"
        assert mount.replies[0] == b"03390A#"  # bare hex, no '=' -> v3
        assert mount.dialect_name == "v3"

    def test_site_push_uses_binary_commands(self):
        mount = MockMount(site=SITE, clock=CLOCK, firmware="v3")
        mount.connect()
        assert mount.sent[1] == b":" + CPH_LOCATION + b"#"
        assert mount.sent[2] == b":" + CPH_TIME + b"#"
        # applied silently, no ack (like the live old v3 firmware behind
        # the WiFi adapter)
        assert mount.replies[1] is None
        assert mount.replies[2] is None
        assert mount.site_state["location_bytes"] == CPH_LOCATION[1:]
        assert mount.site_state["latitude"] == (55, 40, 34, "N")
        # longitude sign pinned: Copenhagen is EAST -> E/W flag byte 0
        assert mount.site_state["longitude"] == (12, 34, 6, "E")
        assert mount.site_state["time_bytes"] == CPH_TIME[1:]
        assert mount.site_state["time"]["utc_offset_hours"] == 2
        assert mount.site_state["time"]["dst"] is False

    def test_queries_get_bare_replies(self):
        mount = MockMount(
            firmware="v3", version="03390A", ra_hours=12.5, dec_deg=45.5,
            tracking_mode=2, alignment_stars=1, slewing=True,
        )
        mount.connect()
        ra, dec = codec.parse_ra_dec_hex(mount.send(b"E"))
        assert ra == pytest.approx(12.5, abs=24 / 65536)
        assert dec == pytest.approx(45.5, abs=360 / 65536)
        assert mount.send(b"t") == "\x02"  # raw char, not ASCII digit
        assert mount.send(b"J") == "\x01"
        assert mount.send(b"L") == "1"
        assert mount.get_version() == "3.57.10"

    def test_forced_protocol_skips_autodetect(self):
        mount = MockMount(site=SITE, clock=CLOCK, firmware="v3", protocol="v3")
        mount.connect()
        assert b"V" not in mount.commands  # no :V# round-trip when forced
        assert mount.dialect_name == "v3"
        assert mount.sent[0] == b":" + CPH_LOCATION + b"#"  # binary location first

    def test_scripted_reply_bare_payload_stays_bare(self):
        mount = MockMount(firmware="v3", script={b"E": "8555,205A"})  # -> '8555,205A#'
        mount.connect()
        assert mount.send(b"E") == "8555,205A"


class TestDialectDetectionErrors:
    def test_version_error_reply_raises_mount_error(self):
        mount = MockMount(firmware="v4", script={b"V": "!4"})
        with pytest.raises(MountError) as excinfo:
            mount.connect()
        assert excinfo.value.code == 4
        assert "not initialized" in str(excinfo.value)


class TestRecording:
    def test_sent_records_wire_bytes_str_commands_coerced(self):
        mount: MountClient = MockMount(site=SITE, clock=CLOCK, firmware="v4")
        mount.connect()
        mount.send_raw("GR")  # str passthrough
        assert mount.sent[-1] == b":GR#"  # type: ignore[attr-defined]
        assert mount.commands[-1] == b"GR"  # type: ignore[attr-defined]

    def test_link_description_names_firmware(self):
        assert MockMount(firmware="v3").link_description() == "mock://mount/v3"
        assert MockMount(firmware="v4").link_description() == "mock://mount/v4"

    def test_disconnect_clears_state(self):
        mount = MockMount(firmware="v4")
        mount.connect()
        mount.disconnect()
        assert not mount.is_connected
        with pytest.raises(NotConnectedError):
            mount.send(b"GR")

    def test_fail_open(self):
        from synscan_controller.link.errors import LinkUnreachable

        mount = MockMount(fail_open=LinkUnreachable("cannot reach mount"))
        with pytest.raises(LinkUnreachable):
            mount.connect()
        assert not mount.is_connected


class TestMockGoto:
    """MockMount emulates the goto sequence of both dialects: the slew starts
    on the goto command and arrival is reported after ``slew_polls`` slewing
    queries (``:L#``)."""

    def test_v4_stage_target_then_slew(self):
        mount = MockMount(firmware="v4", slew_polls=2)
        mount.connect()
        assert mount.send(b"Sr12:30:00") == ""
        assert mount.send(b"Sd-45*30'00") == ""
        assert not mount.slewing  # staging alone does not slew
        assert mount.send(b"MS") == ""
        assert mount.slewing
        assert mount.send(b"L") == "1"
        assert mount.send(b"L") == "1"
        assert mount.send(b"L") == "0"  # arrival reported
        assert not mount.slewing
        assert mount.ra_hours == pytest.approx(12.5)
        assert mount.dec_deg == pytest.approx(-45.5)

    def test_v3_precise_goto_command(self):
        mount = MockMount(firmware="v3", slew_polls=1)
        mount.connect()
        reply = mount.send_raw(b"r80000000,40000000")  # RA 12 h, Dec +90 deg
        assert reply.ok and reply.raw == b"#"  # bare ack
        assert mount.slewing
        assert mount.send(b"L") == "1"
        assert mount.send(b"L") == "0"
        assert not mount.slewing
        assert mount.ra_hours == pytest.approx(12.0, abs=1e-6)
        assert mount.dec_deg == pytest.approx(90.0, abs=1e-4)

    def test_slew_polls_zero_arrives_on_first_query(self):
        mount = MockMount(firmware="v4", slew_polls=0)
        mount.connect()
        mount.send(b"Sr12:30:00")
        mount.send(b"Sd+45*30'00")
        mount.send(b"MS")
        assert mount.send(b"L") == "0"
        assert mount.ra_hours == pytest.approx(12.5)
        assert mount.dec_deg == pytest.approx(45.5)

    def test_goto_error_reply_raises(self):
        mount = MockMount(firmware="v4", script={b"MS": "!2"})
        mount.connect()
        with pytest.raises(MountError, match="motor not stopped"):
            mount.send(b"MS")


class TestMockNudgeStop:
    """MockMount emulates the :P motor passthrough (nudge) and :M abort
    (stop) in both firmware dialects, with dialect-correct ack framing."""

    def test_v4_passthrough_variable_starts_manual_slew(self):
        mount = MockMount(firmware="v4")
        mount.connect()
        reply = mount.send_raw(b"P\x03\x11\x06\x02\x58\x00\x00")  # N @ 150 arcsec/s
        assert reply.ok and reply.raw == b"=#"  # v4 ack framing
        assert mount.slewing
        assert mount.nudges == [("N", 3, 600)]
        # a manual nudge does NOT auto-arrive: :L# keeps answering 1
        assert mount.send(b"L") == "1"
        assert mount.send(b"L") == "1"
        assert mount.slewing

    def test_v3_passthrough_bare_ack(self):
        mount = MockMount(firmware="v3", version="03390A")
        mount.connect()
        reply = mount.send_raw(b"P\x02\x10\x24\x06\x00\x00\x00")  # W fixed rate 6
        assert reply.ok and reply.raw == b"#"  # v3 bare ack
        assert mount.slewing
        assert mount.nudges == [("W", 2, 6)]

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_rate_zero_passthrough_stops_the_axis(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A")
        mount.connect()
        mount.send(b"P\x03\x11\x06\x02\x58\x00\x00")  # nudge N
        assert mount.slewing
        ack = mount.send_raw(b"P\x02\x11\x25\x00\x00\x00\x00")  # rate 0 on Dec axis
        assert ack.ok
        assert not mount.slewing
        assert mount.send(b"L") == "0"

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_abort_command_m_aborts_any_slew(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A", slew_polls=100)
        mount.connect()
        mount.goto(12.5, 45.5)  # goto slew in progress
        assert mount.slewing
        ack = mount.send_raw(b"M")
        assert ack.ok and ack.raw == (b"#" if firmware == "v3" else b"=#")
        assert not mount.slewing
        assert mount.send(b"L") == "0"

    def test_v4_abort_does_not_collide_with_ms_goto(self):
        mount = MockMount(firmware="v4", slew_polls=2)
        mount.connect()
        mount.send(b"Sr12:30:00")
        mount.send(b"Sd+45*30'00")
        assert mount.send(b"MS") == ""  # :MS# still starts a goto
        assert mount.slewing
        mount.send(b"M")  # :M# aborts it
        assert not mount.slewing
