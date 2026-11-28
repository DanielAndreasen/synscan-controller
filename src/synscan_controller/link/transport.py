"""Real transports to the SynScan WiFi adapter.

The adapter bridges TCP port 4030 (primary) and UDP port 11880 (fallback)
to the SynScan serial protocol: commands are ``':'``-prefixed,
``'#'``-terminated ASCII; replies are ``'#'``-terminated.  This module
owns the sockets only — framing lives in :mod:`.codec`.

All transports raise :class:`LinkUnreachable` when the mount cannot be
reached, :class:`LinkTimeout` when no complete reply arrives within the
timeout, and :class:`LinkError` on other link failures.
"""

from __future__ import annotations

import select
import socket
import time
from abc import ABC, abstractmethod

from ..config import TCP_PORT, UDP_PORT, Config
from .errors import LinkError, LinkTimeout, LinkUnreachable

_REPLY_END = b"#"


class Transport(ABC):
    """A bidirectional byte pipe to the mount with '#'-reply framing."""

    @property
    @abstractmethod
    def label(self) -> str:
        """Short transport name, e.g. ``tcp`` / ``udp``."""

    @property
    @abstractmethod
    def is_open(self) -> bool: ...

    @abstractmethod
    def open(self) -> None:
        """Open the link; raise :class:`LinkUnreachable` if not reachable."""

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def sendall(self, data: bytes) -> None: ...

    @abstractmethod
    def read_reply(self, timeout: float | None = None) -> bytes:
        """Read one ``'#'``-terminated reply (prefix and terminator included).

        Bytes past the terminator stay buffered for the next call.
        ``timeout`` overrides the transport's default reply timeout for
        this one call (used to drain an optional ack without blocking).
        """

    def describe(self) -> str:
        """Human-readable endpoint, e.g. ``127.0.0.1:4030``."""
        return self.label


class _StreamTransport(Transport):
    """Shared framing/timeout logic for socket-based transports."""

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._buf = b""

    def describe(self) -> str:
        return f"{self.host}:{self.port}"

    def _extract_reply(self) -> bytes:
        idx = self._buf.find(_REPLY_END)
        if idx < 0:
            raise LinkError("internal: no complete reply in buffer")
        raw, self._buf = self._buf[: idx + 1], self._buf[idx + 1 :]
        return raw

    def _deadline(self, timeout: float | None = None) -> float:
        return time.monotonic() + (self.timeout if timeout is None else timeout)


class TcpTransport(_StreamTransport):
    """TCP transport — the primary link to the WiFi adapter (:4030)."""

    def __init__(self, host: str, port: int = TCP_PORT, timeout: float = 5.0) -> None:
        super().__init__(host, port, timeout)
        self._sock: socket.socket | None = None

    @property
    def label(self) -> str:
        return "tcp"

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    def open(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection(
                (self.host, self.port), timeout=self.timeout
            )
        except OSError as e:
            raise LinkUnreachable(
                f"cannot reach mount at tcp://{self.host}:{self.port}: {e}"
            ) from e
        sock.settimeout(self.timeout)
        self._sock = sock
        self._buf = b""

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._buf = b""

    def sendall(self, data: bytes) -> None:
        if self._sock is None:
            raise LinkError("tcp transport is not open")
        try:
            self._sock.sendall(data)
        except OSError as e:
            raise LinkError(f"send to mount failed: {e}") from e

    def read_reply(self, timeout: float | None = None) -> bytes:
        if self._sock is None:
            raise LinkError("tcp transport is not open")
        effective = self.timeout if timeout is None else timeout
        deadline = self._deadline(timeout)
        while _REPLY_END not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LinkTimeout(
                    f"no reply from {self.host}:{self.port} within {effective}s"
                )
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(4096)
            except TimeoutError as e:
                raise LinkTimeout(
                    f"no reply from {self.host}:{self.port} within {effective}s"
                ) from e
            except OSError as e:
                raise LinkError(f"read from mount failed: {e}") from e
            if not chunk:
                raise LinkError(f"mount {self.host}:{self.port} closed the connection")
            self._buf += chunk
        return self._extract_reply()


class UdpTransport(_StreamTransport):
    """UDP transport — the fallback link to the WiFi adapter (:11880)."""

    def __init__(self, host: str, port: int = UDP_PORT, timeout: float = 5.0) -> None:
        super().__init__(host, port, timeout)
        self._sock: socket.socket | None = None

    @property
    def label(self) -> str:
        return "udp"

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    def open(self) -> None:
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        self._sock = sock
        self._buf = b""

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._buf = b""

    def sendall(self, data: bytes) -> None:
        if self._sock is None:
            raise LinkError("udp transport is not open")
        try:
            self._sock.sendto(data, (self.host, self.port))
        except OSError as e:
            raise LinkError(f"send to mount failed: {e}") from e

    def read_reply(self, timeout: float | None = None) -> bytes:
        if self._sock is None:
            raise LinkError("udp transport is not open")
        effective = self.timeout if timeout is None else timeout
        deadline = self._deadline(timeout)
        while _REPLY_END not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LinkTimeout(
                    f"no reply from {self.host}:{self.port} within {effective}s"
                )
            ready, _, _ = select.select([self._sock], [], [], remaining)
            if not ready:
                raise LinkTimeout(
                    f"no reply from {self.host}:{self.port} within {effective}s"
                )
            try:
                chunk, _addr = self._sock.recvfrom(4096)
            except OSError as e:
                raise LinkError(f"read from mount failed: {e}") from e
            self._buf += chunk
        return self._extract_reply()


class AutoTransport(Transport):
    """TCP primary with UDP fallback, per the WiFi adapter's two ports."""

    def __init__(
        self, host: str, port: int = TCP_PORT, udp_port: int = UDP_PORT, timeout: float = 5.0
    ) -> None:
        self._tcp = TcpTransport(host, port, timeout)
        self._udp = UdpTransport(host, udp_port, timeout)
        self._active: Transport | None = None

    @property
    def label(self) -> str:
        return self._active.label if self._active is not None else "auto"

    @property
    def is_open(self) -> bool:
        return self._active is not None and self._active.is_open

    def open(self) -> None:
        if self._active is not None:
            return
        try:
            self._tcp.open()
            self._active = self._tcp
            return
        except LinkUnreachable:
            self._udp.open()
            self._active = self._udp

    def close(self) -> None:
        for transport in (self._tcp, self._udp):
            transport.close()
        self._active = None

    def sendall(self, data: bytes) -> None:
        if self._active is None:
            raise LinkError("auto transport is not open")
        self._active.sendall(data)

    def read_reply(self, timeout: float | None = None) -> bytes:
        if self._active is None:
            raise LinkError("auto transport is not open")
        return self._active.read_reply(timeout)

    def describe(self) -> str:
        if self._active is None:
            return f"{self._tcp.host} (tcp:{self._tcp.port}, udp:{self._udp.port})"
        return self._active.describe()


def make_transport(config: Config) -> Transport:
    """Build the transport selected by ``config.transport``."""
    if config.transport == "tcp":
        return TcpTransport(config.host, config.port, config.timeout)
    if config.transport == "udp":
        return UdpTransport(config.host, config.udp_port, config.timeout)
    return AutoTransport(
        config.host, config.port, config.udp_port, config.timeout
    )
