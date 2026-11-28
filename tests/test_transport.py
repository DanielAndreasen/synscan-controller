"""Transport tests against real loopback TCP/UDP sockets (headless)."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from synscan_controller.config import Config, SiteConfig
from synscan_controller.link.errors import LinkError, LinkTimeout, LinkUnreachable
from synscan_controller.link.transport import (
    AutoTransport,
    TcpTransport,
    UdpTransport,
    make_transport,
)


def _serve_tcp(reply: bytes, hold: float = 0.0) -> tuple[int, threading.Thread]:
    """One-shot TCP server: read one '#'-terminated command, send ``reply``."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def run() -> None:
        conn, _ = srv.accept()
        data = b""
        while b"#" not in data:
            chunk = conn.recv(1024)
            if not chunk:
                break
            data += chunk
        if hold:
            time.sleep(hold)
        if reply:
            conn.sendall(reply)
        conn.close()
        srv.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return port, thread


def _serve_udp(reply: bytes, hold: float = 0.0) -> tuple[int, threading.Thread]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    def run() -> None:
        data, addr = sock.recvfrom(1024)
        if hold:
            time.sleep(hold)
        if reply:
            sock.sendto(reply, addr)
        sock.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return port, thread


def _unused_tcp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class TestTcpTransport:
    def test_roundtrip_and_framing(self):
        port, thread = _serve_tcp(b"=OK#")
        transport = TcpTransport("127.0.0.1", port, timeout=2.0)
        transport.open()
        assert transport.is_open
        assert transport.label == "tcp"
        transport.sendall(b":GR#")
        assert transport.read_reply() == b"=OK#"
        transport.close()
        assert not transport.is_open
        thread.join(timeout=2)

    def test_multi_part_replies_buffered(self):
        port, thread = _serve_tcp(b"=1#=2#=3#")
        transport = TcpTransport("127.0.0.1", port, timeout=2.0)
        transport.open()
        transport.sendall(b":X#")
        assert transport.read_reply() == b"=1#"
        assert transport.read_reply() == b"=2#"
        assert transport.read_reply() == b"=3#"
        transport.close()
        thread.join(timeout=2)

    def test_timeout_when_mount_silent(self):
        port, thread = _serve_tcp(b"", hold=1.0)
        transport = TcpTransport("127.0.0.1", port, timeout=0.2)
        transport.open()
        transport.sendall(b":GR#")
        with pytest.raises(LinkTimeout):
            transport.read_reply()
        transport.close()
        thread.join(timeout=2)

    def test_unreachable_raises_clear_error(self):
        transport = TcpTransport("127.0.0.1", _unused_tcp_port(), timeout=1.0)
        with pytest.raises(LinkUnreachable, match="cannot reach mount"):
            transport.open()
        assert not transport.is_open

    def test_send_before_open_rejected(self):
        transport = TcpTransport("127.0.0.1", 1, timeout=1.0)
        with pytest.raises(LinkError):
            transport.sendall(b":GR#")


class TestUdpTransport:
    def test_roundtrip(self):
        port, thread = _serve_udp(b"=12:34:56#")
        transport = UdpTransport("127.0.0.1", port, timeout=2.0)
        transport.open()
        assert transport.label == "udp"
        transport.sendall(b":GR#")
        assert transport.read_reply() == b"=12:34:56#"
        transport.close()
        thread.join(timeout=2)

    def test_timeout(self):
        port, thread = _serve_udp(b"", hold=1.0)
        transport = UdpTransport("127.0.0.1", port, timeout=0.2)
        transport.open()
        transport.sendall(b":GR#")
        with pytest.raises(LinkTimeout):
            transport.read_reply()
        transport.close()
        thread.join(timeout=2)


class TestAutoTransport:
    def test_prefers_tcp(self):
        tcp_port, tcp_thread = _serve_tcp(b"=tcp#")
        udp_port, udp_thread = _serve_udp(b"=udp#")
        transport = AutoTransport("127.0.0.1", tcp_port, udp_port, timeout=2.0)
        transport.open()
        assert transport.label == "tcp"
        transport.sendall(b":e#")
        assert transport.read_reply() == b"=tcp#"
        transport.close()
        tcp_thread.join(timeout=2)
        udp_thread.join(timeout=2)

    def test_falls_back_to_udp(self):
        udp_port, udp_thread = _serve_udp(b"=udp#")
        transport = AutoTransport("127.0.0.1", _unused_tcp_port(), udp_port, timeout=2.0)
        transport.open()
        assert transport.label == "udp"
        transport.sendall(b":e#")
        assert transport.read_reply() == b"=udp#"
        transport.close()
        udp_thread.join(timeout=2)

    def test_udp_fallback_times_out_when_nothing_listens(self):
        # UDP cannot detect "unreachable" at open(); the failure surfaces
        # as a LinkTimeout on read instead.
        transport = AutoTransport(
            "127.0.0.1", _unused_tcp_port(), _unused_tcp_port(), timeout=0.2
        )
        transport.open()
        assert transport.label == "udp"
        transport.sendall(b":e#")
        with pytest.raises(LinkTimeout):
            transport.read_reply()
        transport.close()


class TestMakeTransport:
    def _config(self, transport: str) -> Config:
        return Config(
            host="127.0.0.1",
            port=4030,
            udp_port=11880,
            transport=transport,
            site=SiteConfig(55.0, 12.0, "UTC"),
        )

    def test_tcp(self):
        assert isinstance(make_transport(self._config("tcp")), TcpTransport)

    def test_udp(self):
        assert isinstance(make_transport(self._config("udp")), UdpTransport)

    def test_auto(self):
        assert isinstance(make_transport(self._config("auto")), AutoTransport)
