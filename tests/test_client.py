"""Client tests: dialect autodetect + handshake, status parsing and site/time
push via MockMount (both firmware dialects), plus end-to-end SynScanClient
roundtrips over a loopback TCP socket (v4 and v3 wire protocols)."""

from __future__ import annotations

import socket
import threading
from datetime import UTC, datetime, timedelta

import pytest

from synscan_controller.config import SiteConfig
from synscan_controller.link import codec
from synscan_controller.link.client import MountStatus, SynScanClient
from synscan_controller.link.errors import MountError, NotConnectedError
from synscan_controller.link.mock_mount import MockMount
from synscan_controller.link.transport import TcpTransport

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")
FIXED_NOW = datetime(2025, 1, 15, 22, 30, 0, tzinfo=UTC)  # 23:30 local, UTC+1


def fixed_clock() -> datetime:
    return FIXED_NOW


class TestHandshakeV4:
    def test_autodetect_then_push_site_time(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", version="042507")
        mount.connect()
        assert mount.connect_count == 1
        # :V# autodetect first, then the v4 ASCII site/time push
        assert mount.commands[:6] == [
            b"V",
            b"W+012*34",
            b"S+55*41",
            b"T+01",  # Copenhagen standard time in January
            b"h01/15/25",
            b"s23*30*00",
        ]
        assert mount.dialect_name == "v4"
        assert mount.get_version() == "4.37.7"

    def test_forced_protocol_skips_detection(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", protocol="v4")
        mount.connect()
        assert b"V" not in mount.commands
        assert mount.commands == [
            b"W+012*34",
            b"S+55*41",
            b"T+01",
            b"h01/15/25",
            b"s23*30*00",
        ]
        assert mount.dialect_name == "v4"

    def test_connect_without_site_only_detects(self):
        mount = MockMount(firmware="v4")
        mount.connect()
        assert mount.commands == [b"V"]

    def test_version_error_reply_fails_connect(self):
        mount = MockMount(firmware="v4", script={b"V": "!4"})
        with pytest.raises(MountError, match="not initialized"):
            mount.connect()
        assert not mount.is_connected or mount.dialect is None


class TestHandshakeV3:
    def test_autodetect_then_push_binary_site_time(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v3", version="03390A")
        mount.connect()
        local = SITE.local_time(FIXED_NOW)  # 2025-01-15 23:30, UTC+1
        assert mount.commands == [
            b"V",
            codec.cmd_set_location_v3(SITE.latitude, SITE.longitude),
            codec.cmd_set_time_v3(local, timedelta(hours=1)),
        ]
        # exact pinned bytes: Copenhagen 55d40'34"N 12d34'06"E (E flag 0)
        assert mount.commands[1] == bytes([0x57, 55, 40, 34, 0, 12, 34, 6, 0])
        assert mount.commands[2] == bytes([0x48, 23, 30, 0, 1, 15, 25, 1, 0])
        assert mount.dialect_name == "v3"
        assert mount.get_version() == "3.57.10"


class TestStatusParsing:
    def test_get_ra_dec_v4(self):
        mount = MockMount(ra_hours=12.5, dec_deg=45.5, firmware="v4")
        mount.connect()
        assert mount.get_ra_dec() == (12.5, 45.5)

    def test_get_ra_dec_v3_hex_quantized(self):
        mount = MockMount(ra_hours=12.5, dec_deg=45.5, firmware="v3")
        mount.connect()
        ra, dec = mount.get_ra_dec()
        assert ra == pytest.approx(12.5, abs=24 / 65536)
        assert dec == pytest.approx(45.5, abs=360 / 65536)

    def test_get_status_fields_v4(self):
        mount = MockMount(
            ra_hours=1.25,
            dec_deg=-10.5,
            tracking_mode=2,
            tracking_rate_qas=60,
            alignment_stars=3,
            slewing=False,
        )
        mount.connect()
        status = mount.get_status()
        assert status == MountStatus(
            ra_hours=1.25,
            dec_deg=-10.5,
            tracking_mode=2,
            tracking_rate_qas=60,
            alignment_stars=3,
            slewing=False,
        )
        assert status.tracking_mode_name == "equatorial"
        assert status.tracking_rate_arcsec_per_sec == 15.0
        assert status.aligned

    def test_get_status_fields_v3_no_rate_query(self):
        mount = MockMount(
            firmware="v3",
            version="03390A",
            ra_hours=6.0,
            dec_deg=-30.0,
            tracking_mode=2,
            alignment_stars=1,
            slewing=True,
        )
        mount.connect()
        status = mount.get_status()
        assert status.ra_hours == pytest.approx(6.0, abs=24 / 65536)
        assert status.dec_deg == pytest.approx(-30.0, abs=360 / 65536)
        assert status.tracking_mode == 2
        assert status.tracking_rate_qas is None
        assert status.tracking_rate_arcsec_per_sec is None
        assert status.alignment_stars == 1
        assert status.slewing
        assert status.aligned

    def test_slewing(self):
        mount = MockMount(slewing=True)
        mount.connect()
        assert mount.is_slewing()

    def test_error_reply_raises_mount_error(self):
        mount = MockMount(script={b"j": "!2"})
        mount.connect()
        with pytest.raises(MountError) as excinfo:
            mount.get_alignment_stars()
        assert excinfo.value.code == 2
        assert "motor not stopped" in str(excinfo.value)

    def test_non_hex_error_code_raises_protocol_error_not_valueerror(self):
        # reviewer item 4: '!ZZ#' must surface as ProtocolError (clear message),
        # not a bare ValueError from int("ZZ", 16)
        from synscan_controller.link.codec import ProtocolError

        mount = MockMount(script={b"j": "!ZZ#"})
        mount.connect()
        with pytest.raises(ProtocolError, match="bad error code") as excinfo:
            mount.get_alignment_stars()
        assert type(excinfo.value) is ProtocolError


class TestPushSiteAndTime:
    def test_explicit_now_v4(self):
        mount = MockMount(firmware="v4")  # no site -> connect only detects
        mount.connect()
        mount.commands.clear()
        mount.push_site_and_time(SITE, FIXED_NOW)
        assert mount.commands == [
            b"W+012*34",
            b"S+55*41",
            b"T+01",
            b"h01/15/25",
            b"s23*30*00",
        ]

    def test_explicit_now_v3_binary(self):
        mount = MockMount(firmware="v3", version="03390A")
        mount.connect()
        mount.commands.clear()
        mount.push_site_and_time(SITE, FIXED_NOW)
        local = SITE.local_time(FIXED_NOW)
        assert mount.commands == [
            codec.cmd_set_location_v3(SITE.latitude, SITE.longitude),
            codec.cmd_set_time_v3(local, local.utcoffset() or timedelta(0)),
        ]

    def test_dst_offset_summer(self):
        summer = datetime(2025, 7, 15, 10, 0, 0, tzinfo=UTC)  # 12:00 local, UTC+2
        mount = MockMount(firmware="v4")
        mount.connect()
        mount.commands.clear()
        mount.push_site_and_time(SITE, summer)
        assert b"T+02" in mount.commands
        assert b"s12*00*00" in mount.commands


def _serve_synscan(replies: dict[bytes, bytes]) -> tuple[int, list[bytes], threading.Thread]:
    """Tiny SynScan-speaking TCP server mapping command bytes to replies."""
    received: list[bytes] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def run() -> None:
        conn, _ = srv.accept()
        buf = b""
        try:
            while True:
                while b"#" not in buf:
                    chunk = conn.recv(1024)
                    if not chunk:
                        return
                    buf += chunk
                idx = buf.index(b"#")
                command, buf = buf[: idx + 1], buf[idx + 1 :]
                received.append(command)
                conn.sendall(replies.get(command, b"!0#"))
        finally:
            conn.close()
            srv.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return port, received, thread


V4_REPLIES = {
    b":V#": b"=042507#",
    b":GR#": b"=12:30:00#",
    b":GD#": b"=+45*30'00#",
    b":GT#": b"=00003C#",
    b":t#": b"=2#",
    b":j#": b"=1#",
    b":L#": b"=0#",
    b":W+012*34#": b"=#",
    b":S+55*41#": b"=#",
    b":T+01#": b"=#",
    b":h01/15/25#": b"=#",
    b":s23*30*00#": b"=#",
}


class TestSynScanClientOverTcp:
    def test_end_to_end_roundtrip_v4(self):
        port, received, thread = _serve_synscan(V4_REPLIES)
        transport = TcpTransport("127.0.0.1", port, timeout=2.0)
        client = SynScanClient(transport, site=SITE, clock=fixed_clock)
        client.connect()
        assert client.is_connected
        assert client.dialect_name == "v4"
        # :V# autodetect went out first, then site/time pushed on connect
        assert received[0] == b":V#"
        assert received[1] == b":W+012*34#"
        assert b":s23*30*00#" in received
        assert client.get_version() == "4.37.7"
        status = client.get_status()
        assert status.ra_hours == 12.5
        assert status.dec_deg == 45.5
        assert status.tracking_mode == 2
        assert status.tracking_rate_qas == 60
        assert status.alignment_stars == 1
        assert not status.slewing
        client.disconnect()
        assert not client.is_connected
        thread.join(timeout=2)

    def test_end_to_end_roundtrip_v3(self):
        local = SITE.local_time(FIXED_NOW)
        replies = {
            b":V#": b"03390A#",  # bare hex -> v3 detected
            b":E#": b"8555,205A#",
            b":t#": b"\x02#",
            b":J#": b"\x01#",
            b":L#": b"0#",
            b":" + codec.cmd_set_location_v3(SITE.latitude, SITE.longitude) + b"#": b"#",
            b":" + codec.cmd_set_time_v3(local, local.utcoffset() or timedelta(0)) + b"#": b"#",
        }
        port, received, thread = _serve_synscan(replies)
        client = SynScanClient(
            TcpTransport("127.0.0.1", port, timeout=2.0), site=SITE, clock=fixed_clock
        )
        client.connect()
        assert client.dialect_name == "v3"
        assert received[0] == b":V#"
        # binary :W/:H pushed on connect
        assert received[1] == b":" + codec.cmd_set_location_v3(SITE.latitude, SITE.longitude) + b"#"
        assert client.get_version() == "3.57.10"
        status = client.get_status()
        assert status.ra_hours == pytest.approx(0x8555 / 65536 * 24)
        assert status.dec_deg == pytest.approx(0x205A / 65536 * 360)
        assert status.tracking_mode == 2
        assert status.tracking_rate_qas is None  # v3 has no rate query
        assert status.alignment_stars == 1
        assert not status.slewing
        client.disconnect()
        thread.join(timeout=2)

    def test_forced_v3_skips_version_query(self):
        local = SITE.local_time(FIXED_NOW)
        replies = {
            b":" + codec.cmd_set_location_v3(SITE.latitude, SITE.longitude) + b"#": b"#",
            b":" + codec.cmd_set_time_v3(local, local.utcoffset() or timedelta(0)) + b"#": b"#",
            b":V#": b"03390A#",
        }
        port, received, thread = _serve_synscan(replies)
        client = SynScanClient(
            TcpTransport("127.0.0.1", port, timeout=2.0),
            site=SITE,
            clock=fixed_clock,
            protocol="v3",
        )
        client.connect()
        assert received[0].startswith(b":W")  # no :V# when forced
        assert client.dialect_name == "v3"
        client.disconnect()
        thread.join(timeout=2)

    def test_send_raw_returns_reply_object(self):
        port, _received, thread = _serve_synscan(
            {b":V#": b"=042507#", b":L#": b"=1#", b":ZZ#": b"!0#"}
        )
        client = SynScanClient(TcpTransport("127.0.0.1", port, timeout=2.0))
        client.connect()
        reply = client.send_raw("L")
        assert reply.ok and reply.payload == "1"
        err = client.send_raw("ZZ")
        assert not err.ok and err.error_code == 0
        client.disconnect()
        thread.join(timeout=2)

    def test_send_while_disconnected_raises(self):
        client = SynScanClient(TcpTransport("127.0.0.1", 1, timeout=0.5))
        with pytest.raises(NotConnectedError):
            client.send("GR")

    def test_error_reply_raises_via_send(self):
        port, _received, thread = _serve_synscan({b":V#": b"=040700#", b":j#": b"!4#"})
        client = SynScanClient(TcpTransport("127.0.0.1", port, timeout=2.0))
        client.connect()
        with pytest.raises(MountError, match="not initialized"):
            client.send(b"j")
        client.disconnect()
        thread.join(timeout=2)

    def test_autodetect_error_reply_fails_connect(self):
        port, _received, thread = _serve_synscan({b":V#": b"!4#"})
        client = SynScanClient(TcpTransport("127.0.0.1", port, timeout=2.0))
        with pytest.raises(MountError, match="not initialized"):
            client.connect()
        client.disconnect()
        thread.join(timeout=2)


class TestGoto:
    """goto: correct per-dialect wire sequence, slew state, arrival polling."""

    def test_goto_v4_wire_sequence(self):
        mount = MockMount(firmware="v4")
        mount.connect()
        mount.goto(12.5, 45.5)
        # v4 ASCII: stage target RA, stage target Dec, then slew (:MS#)
        assert mount.commands[-3:] == [b"Sr12:30:00", b"Sd+45*30'00", b"MS"]
        assert mount.sent[-3:] == [b":Sr12:30:00#", b":Sd+45*30'00#", b":MS#"]
        assert mount.slewing

    def test_goto_v3_wire_bytes(self):
        mount = MockMount(firmware="v3", version="03390A")
        mount.connect()
        mount.goto(12.0, 0.0)
        # v3 hex: single precise GOTO command, bare '#' ack
        assert mount.commands[-1] == b"r80000000,00000000"
        assert mount.sent[-1] == b":r80000000,00000000#"
        assert mount.replies[-1] == b"#"
        assert mount.slewing

    def test_goto_marks_slewing_queryable(self):
        mount = MockMount(firmware="v4", slew_polls=3)
        mount.connect()
        assert not mount.is_slewing()
        mount.goto(12.5, 45.5)
        assert mount.is_slewing()  # :L# -> 1 while the slew runs

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_wait_for_arrival_polls_until_mount_reports_arrival(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A", slew_polls=2)
        mount.connect()
        mount.goto(12.5, -45.5)
        status = mount.wait_for_arrival(poll_interval=0, timeout=10)
        assert not status.slewing
        assert status.ra_hours == pytest.approx(12.5, abs=0.01)
        assert status.dec_deg == pytest.approx(-45.5, abs=0.01)
        # the mount reports arrival only via the slewing query (:L#)
        assert mount.commands.count(codec.V3_CMD_SLEWING if firmware == "v3" else codec.V4_CMD_SLEWING) >= 2

    def test_wait_for_arrival_returns_immediately_when_idle(self):
        mount = MockMount(firmware="v4", ra_hours=1.0, dec_deg=2.0)
        mount.connect()
        status = mount.wait_for_arrival(poll_interval=0, timeout=10)
        assert not status.slewing
        assert status.ra_hours == pytest.approx(1.0)

    def test_wait_for_arrival_times_out(self):
        from synscan_controller.link.errors import LinkTimeout

        mount = MockMount(firmware="v4", script={b"L": "1"})  # never reports arrival
        mount.connect()
        with pytest.raises(LinkTimeout, match="slew"):
            mount.wait_for_arrival(poll_interval=0, timeout=0)

    def test_goto_rejects_invalid_coordinates_before_sending(self):
        from synscan_controller.link.codec import ProtocolError

        mount = MockMount(firmware="v4")
        mount.connect()
        mount.commands.clear()
        with pytest.raises(ProtocolError, match="RA out of range"):
            mount.goto(24.5, 0.0)
        with pytest.raises(ProtocolError, match="Dec out of range"):
            mount.goto(0.0, -90.5)
        assert mount.commands == []  # nothing was sent
        assert not mount.slewing


class TestNudgeStop:
    """nudge: directional slew via the dialect's motor-passthrough command;
    stop: abort (:M#) + rate-0 :P on both axes. Both dialects, pinned bytes."""

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_nudge_sends_variable_passthrough_and_starts_slew(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A")
        mount.connect()
        mount.commands.clear()
        mount.sent.clear()
        mount.replies.clear()
        mount.nudge("N", rate_arcsec_per_sec=150.0)
        # identical command bytes in both dialects; only the reply framing differs
        assert mount.commands == [b"P\x03\x11\x06\x02\x58\x00\x00"]
        assert mount.sent == [b":P\x03\x11\x06\x02\x58\x00\x00#"]
        assert mount.replies == [b"#" if firmware == "v3" else b"=#"]
        assert mount.slewing
        assert mount.nudges == [("N", 3, 600)]  # direction, mode, quarter-arcsec/s

    @pytest.mark.parametrize(
        ("direction", "body"),
        [
            ("N", b"P\x03\x11\x06\x00\x3c\x00\x00"),
            ("S", b"P\x03\x11\x07\x00\x3c\x00\x00"),
            ("E", b"P\x03\x10\x07\x00\x3c\x00\x00"),
            ("W", b"P\x03\x10\x06\x00\x3c\x00\x00"),
        ],
    )
    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_nudge_all_directions_default_rate(self, firmware, direction, body):
        mount = MockMount(firmware=firmware, version="03390A")
        mount.connect()
        mount.commands.clear()
        mount.nudge(direction)  # default rate 15.041 arcsec/s -> 60 quarter-arcsec/s
        assert mount.commands == [body]
        assert mount.slewing

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_timed_nudge_holds_then_stops(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A")
        mount.connect()
        mount.commands.clear()
        slept: list[float] = []
        mount.nudge("E", rate_arcsec_per_sec=150.0, seconds=2.0, sleep=slept.append)
        assert slept == [2.0]
        assert mount.commands == [
            b"P\x03\x10\x07\x02\x58\x00\x00",  # start E slew
            b"M",  # :M# abort
            b"P\x02\x10\x25\x00\x00\x00\x00",  # stop RA axis
            b"P\x02\x11\x25\x00\x00\x00\x00",  # stop Dec axis
        ]
        assert not mount.slewing

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_stop_aborts_a_running_goto(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A", slew_polls=100)
        mount.connect()
        mount.goto(12.5, 45.5)
        assert mount.slewing
        mount.commands.clear()
        mount.sent.clear()
        mount.stop()
        assert mount.commands == [
            b"M",
            b"P\x02\x10\x25\x00\x00\x00\x00",
            b"P\x02\x11\x25\x00\x00\x00\x00",
        ]
        assert mount.sent == [
            b":M#",
            b":P\x02\x10\x25\x00\x00\x00\x00#",
            b":P\x02\x11\x25\x00\x00\x00\x00#",
        ]
        assert not mount.slewing
        assert not mount.is_slewing()  # :L# reports 0 afterwards

    @pytest.mark.parametrize("firmware", ["v3", "v4"])
    def test_stop_aborts_a_manual_nudge(self, firmware):
        mount = MockMount(firmware=firmware, version="03390A")
        mount.connect()
        mount.nudge("W")
        assert mount.slewing
        mount.stop()
        assert not mount.slewing

    def test_nudge_validates_before_sending(self):
        from synscan_controller.link.codec import ProtocolError

        mount = MockMount(firmware="v4")
        mount.connect()
        mount.commands.clear()
        with pytest.raises(ProtocolError, match="direction"):
            mount.nudge("X")
        with pytest.raises(ProtocolError, match="rate"):
            mount.nudge("N", rate_arcsec_per_sec=0.0)
        with pytest.raises(ProtocolError, match="rate"):
            mount.nudge("N", rate_arcsec_per_sec=99999.0)
        with pytest.raises(ProtocolError, match="seconds"):
            mount.nudge("N", seconds=0.0, sleep=lambda s: None)
        with pytest.raises(ProtocolError, match="seconds"):
            mount.nudge("N", seconds=-1.0, sleep=lambda s: None)
        with pytest.raises(ProtocolError, match="seconds"):
            mount.nudge("N", seconds=float("nan"), sleep=lambda s: None)
        assert mount.commands == []  # nothing was sent
        assert not mount.slewing
