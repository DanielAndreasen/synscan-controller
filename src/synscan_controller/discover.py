"""LAN discovery: scan the local subnet(s) for a SynScan WiFi adapter.

The SynScan WiFi adapter bridges TCP :4030 (primary, AP mode) and UDP
:11880 (fallback) to the mount's handset port; in station (LAN) mode it
instead listens on TCP :11882.  ``discover`` probes each host on the
local subnet(s) on all of these ports by sending the version query ``:V#``
over the existing link transport/codec and checking for a valid reply
(:func:`~.link.codec.sniff_dialect` + :func:`~.link.codec.format_version`).

The scan is bounded: a thread pool probes hosts in parallel with a short
per-probe timeout, and candidate subnets default to the machine's own
interfaces (:func:`local_subnets`).  The prober is a small interface
(:class:`Prober`) so tests can fake found / not-found / multiple endpoints
without any real network I/O.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import subprocess
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Protocol

from .config import TCP_PORT, TCP_PORT_LAN, UDP_PORT
from .link import codec
from .link.errors import LinkError
from .link.transport import TcpTransport, Transport, UdpTransport

#: (transport label, port) pairs probed on every host, in probe order.
#: tcp:4030 + udp:11880 cover AP mode; tcp:11882 covers station (LAN) mode.
PROBE_PORTS: tuple[tuple[str, int], ...] = (
    ("tcp", TCP_PORT),
    ("tcp", TCP_PORT_LAN),
    ("udp", UDP_PORT),
)

#: Default per-probe timeout while scanning (short: most hosts are absent).
DEFAULT_SCAN_TIMEOUT = 1.0

#: Default number of parallel probe workers.
DEFAULT_SCAN_WORKERS = 64

#: Largest subnet (in addresses) accepted for expansion.
MAX_SCAN_HOSTS = 65536


@dataclass(frozen=True)
class DiscoveredMount:
    """A SynScan endpoint that answered ``:V#`` during a scan."""

    host: str
    port: int
    transport: str  # "tcp" | "udp"
    dialect: str  # "v3" | "v4"
    version: str  # e.g. "4.37.7"


class Prober(Protocol):
    """Probes one (host, transport, port) for a SynScan endpoint.

    Returns the :class:`DiscoveredMount` when the host answers ``:V#`` with
    a valid reply, else ``None``.  Implementations must not raise on
    unreachable or silent hosts (a probe is best-effort).
    """

    def probe(
        self, host: str, *, transport: str, port: int, timeout: float
    ) -> DiscoveredMount | None: ...


#: Builds the link transport used for one probe (injectable for tests).
TransportFactory = Callable[[str, str, int, float], Transport]


def default_transport_factory(
    host: str, transport: str, port: int, timeout: float
) -> Transport:
    """Real link transport for one probe: TCP :4030/:11882 or UDP :11880."""
    if transport == "udp":
        return UdpTransport(host, port, timeout)
    return TcpTransport(host, port, timeout)


class LinkProber:
    """Probes over the real link layer: open, send ``:V#``, validate the reply.

    A host counts as found when its ``:V#`` reply is well-formed and not an
    error reply — the reply shape also gives the protocol dialect (``=``-prefixed
    ⇒ v4, bare hex ⇒ v3) and the firmware version.
    """

    def __init__(
        self, transport_factory: TransportFactory = default_transport_factory
    ) -> None:
        self._transport_factory = transport_factory

    def probe(
        self, host: str, *, transport: str, port: int, timeout: float
    ) -> DiscoveredMount | None:
        link = self._transport_factory(host, transport, port, timeout)
        try:
            link.open()
            link.sendall(codec.encode_command(codec.CMD_VERSION))
            raw = link.read_reply()
            dialect = codec.sniff_dialect(raw)  # ProtocolError on '!code#' replies
            reply = codec.parse_reply(raw, dialect)
            if not reply.ok:
                return None
            version = codec.format_version(reply.payload)
        except (LinkError, OSError, ValueError):
            # unreachable, timed out, malformed or error reply: not a mount
            return None
        finally:
            link.close()
        return DiscoveredMount(
            host=host,
            port=port,
            transport=transport,
            dialect=dialect.value,
            version=version,
        )


def expand_subnet(subnet: str, *, max_hosts: int = MAX_SCAN_HOSTS) -> list[str]:
    """Expand a CIDR subnet to the host addresses to probe.

    Network and broadcast addresses are skipped (prefixes up to /30);
    /31 and /32 are probed as-is.  Raises :class:`ValueError` on a bad or
    too-large subnet.
    """
    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError as e:
        raise ValueError(f"invalid subnet {subnet!r}: {e}") from e
    if network.num_addresses > max_hosts:
        raise ValueError(
            f"subnet {subnet} too large ({network.num_addresses} addresses, "
            f"max {max_hosts}); narrow it, e.g. with a /24"
        )
    if network.prefixlen >= 31:
        return [str(address) for address in network]
    return [str(address) for address in network.hosts()]


def _sort_key(found: DiscoveredMount) -> tuple[int, int, bytes, int]:
    """Deterministic scan result order: by host address, tcp before udp."""
    try:
        address = ipaddress.ip_address(found.host)
    except ValueError:
        return (1, 0, found.host.encode(), 0 if found.transport == "tcp" else 1)
    return (0, address.version, address.packed, 0 if found.transport == "tcp" else 1)


def scan(
    hosts: Iterable[str],
    prober: Prober,
    *,
    timeout: float = DEFAULT_SCAN_TIMEOUT,
    workers: int = DEFAULT_SCAN_WORKERS,
    ports: Sequence[tuple[str, int]] = PROBE_PORTS,
) -> list[DiscoveredMount]:
    """Probe every (host, port) pair in parallel; return what answered.

    Bounded: a thread pool of ``workers`` probes with a per-probe ``timeout``.
    A misbehaving prober (raising) cannot abort the scan.  Results are sorted
    by host address with tcp before udp.
    """
    targets = [(host, transport, port) for host in hosts for transport, port in ports]
    found: list[DiscoveredMount] = []
    if not targets:
        return found
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(
                prober.probe, host, transport=transport, port=port, timeout=timeout
            ): (host, transport, port)
            for host, transport, port in targets
        }
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception:  # noqa: BLE001 - one bad probe must not kill the scan
                result = None
            if result is not None:
                found.append(result)
    found.sort(key=_sort_key)
    return found


def local_subnets() -> list[str]:
    """Candidate subnets (CIDR strings) from the machine's own interfaces.

    Prefers ``ip -j addr`` (parsed JSON); falls back to a socket ioctl scan.
    Loopback and down interfaces are skipped.
    """
    subnets = _subnets_from_ip_json()
    if not subnets:
        subnets = _subnets_from_ioctl()
    return sorted(set(subnets))


def _subnets_from_ip_json() -> list[str]:
    """Subnets of all up, non-loopback IPv4 interfaces, via ``ip -j addr``."""
    try:
        proc = subprocess.run(
            ["ip", "-j", "addr"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        interfaces = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []
    if not isinstance(interfaces, list):
        return []
    subnets: list[str] = []
    for iface in interfaces:
        if not isinstance(iface, dict):
            continue
        flags = iface.get("flags") or []
        if "LOOPBACK" in flags or iface.get("operstate") == "DOWN":
            continue
        for info in iface.get("addr_info") or []:
            if not isinstance(info, dict) or info.get("family") != "inet":
                continue
            local, prefixlen = info.get("local"), info.get("prefixlen")
            if not local or prefixlen is None:
                continue
            try:
                network = ipaddress.ip_network(f"{local}/{prefixlen}", strict=False)
            except ValueError:
                continue
            if not network.is_loopback:
                subnets.append(str(network))
    return sorted(set(subnets))


# Linux ioctls: SIOCGIFADDR (interface address), SIOCGIFNETMASK (netmask).
_SIOCGIFADDR = 0x8915
_SIOCGIFNETMASK = 0x891B


def _subnets_from_ioctl() -> list[str]:
    """Linux fallback: SIOCGIFADDR + SIOCGIFNETMASK per interface."""
    try:
        import fcntl
        import struct
    except ImportError:
        return []
    subnets: list[str] = []
    for _index, name in socket.if_nameindex():
        if name == "lo":
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = struct.pack("256s", name[:15].encode("ascii"))
            addr = socket.inet_ntoa(
                fcntl.ioctl(sock.fileno(), _SIOCGIFADDR, packed)[20:24]
            )
            mask = socket.inet_ntoa(
                fcntl.ioctl(sock.fileno(), _SIOCGIFNETMASK, packed)[20:24]
            )
        except OSError:
            continue
        finally:
            sock.close()
        try:
            network = ipaddress.ip_network(f"{addr}/{mask}", strict=False)
        except ValueError:
            continue
        if not network.is_loopback:
            subnets.append(str(network))
    return subnets


__all__ = [
    "DEFAULT_SCAN_TIMEOUT",
    "DEFAULT_SCAN_WORKERS",
    "MAX_SCAN_HOSTS",
    "PROBE_PORTS",
    "DiscoveredMount",
    "LinkProber",
    "Prober",
    "TransportFactory",
    "default_transport_factory",
    "expand_subnet",
    "local_subnets",
    "scan",
]
