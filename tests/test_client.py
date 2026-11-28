"""Client tests: handshake, status parsing and site/time push via MockMount,
plus one end-to-end SynScanClient roundtrip over a loopback TCP socket."""

from __future__ import annotations

import socket
import threading
from datetime import UTC, datetime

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


class TestHandshake:
    def test_connect_pushes_site_time_then_queries_version(self):
        mount = MockMount(site=SITE, clock=fixed_clock, version="042507")
        mount.connect()
        assert mount.connect_count == 1
        assert mount.commands[:5] == [
            "W+012*34",
            "S+55*41",
            "T+01",  # Copenhagen standard time in January
            "h01/15/25",
            "s23*30*00",
        ]
        assert mount.get_version() == "4.37.7"

    def test_connect_without_site_sends_nothing(self):
        mount = MockMount()
        mount.connect()
        assert mount.commands == []


class TestStatusParsing:
    def test_get_ra_dec(self):
        mount = MockMount(ra_hours=12.5, dec_deg=45.5)
        mount.connect()
        assert mount.get_ra_dec() == (12.5, 45.5)

    def test_get_status_fields(self):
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

    def test_slewing(self):
        mount = MockMount(slewing=True)
        mount.connect()
        assert mount.is_slewing()

    def test_error_reply_raises_mount_error(self):
        mount = MockMount(script={"j": "!2"})
        mount.connect()
        with pytest.raises(MountError) as excinfo:
            mount.get_alignment_stars()
        assert excinfo.value.code == 2
        assert "motor not stopped" in str(excinfo.value)


class TestPushSiteAndTime:
    def test_explicit_now(self):
        mount = MockMount()
        mount.connect()
        mount.push_site_and_time(SITE, FIXED_NOW)
        assert mount.commands == [
            "W+012*34",
            "S+55*41",
            "T+01",
            "h01/15/25",
            "s23*30*00",
        ]

    def test_dst_offset(self):
        summer = datetime(2025, 7, 15, 10, 0, 0, tzinfo=UTC)
        mount = MockMount()
        mount.connect()
        mount.push_site_and_time(SITE, summer)
        assert "T+02" in mount.commands
        assert "s12*00*00" in mount.commands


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


class TestSynScanClientOverTcp:
    def test_end_to_end_roundtrip(self):
        port, received, thread = _serve_synscan(
            {
                b":e#": b"=042507#",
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
        )
        transport = TcpTransport("127.0.0.1", port, timeout=2.0)
        client = SynScanClient(transport, site=SITE, clock=fixed_clock)
        client.connect()
        assert client.is_connected
        # correct bytes went out, site/time pushed on connect
        assert received[0] == b":W+012*34#"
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

    def test_send_raw_returns_reply_object(self):
        port, _received, thread = _serve_synscan({b":L#": b"=1#", b":ZZ#": b"!0#"})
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
        port, _received, thread = _serve_synscan({b":j#": b"!4#"})
        client = SynScanClient(TcpTransport("127.0.0.1", port, timeout=2.0))
        client.connect()
        with pytest.raises(MountError, match="not initialized"):
            client.send(codec.cmd_get_alignment())
        client.disconnect()
        thread.join(timeout=2)
