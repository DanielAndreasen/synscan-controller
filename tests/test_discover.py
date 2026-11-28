"""Discovery tests: scan logic with a fake prober (found / not found /
multiple), LinkProber over a stub transport, --save persistence, and the
``discover`` CLI via capsys — no real network I/O anywhere."""

from __future__ import annotations

import json
import subprocess

import pytest

from synscan_controller import cli
from synscan_controller.config import Config, SiteConfig, load_config, save_config
from synscan_controller.discover import (
    DiscoveredMount,
    LinkProber,
    Prober,
    _subnets_from_ip_json,
    expand_subnet,
    scan,
)
from synscan_controller.link.errors import LinkTimeout, LinkUnreachable
from synscan_controller.link.mock_mount import MockMount
from synscan_controller.link.transport import Transport

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")


def make_found(
    host: str,
    transport: str = "tcp",
    port: int | None = None,
    dialect: str = "v4",
    version: str = "4.37.7",
) -> DiscoveredMount:
    if port is None:
        port = 11880 if transport == "udp" else 4030
    return DiscoveredMount(
        host=host, port=port, transport=transport, dialect=dialect, version=version
    )


class FakeProber:
    """Prober test double: answers from a dict, records every probe call."""

    def __init__(
        self, answers: dict[tuple[str, str], DiscoveredMount | None] | None = None
    ) -> None:
        self.answers = answers or {}
        self.calls: list[tuple[str, str, int, float]] = []
        self._answered: set[tuple[str, str]] = set()

    def probe(
        self, host: str, *, transport: str, port: int, timeout: float
    ) -> DiscoveredMount | None:
        self.calls.append((host, transport, port, timeout))
        # a real host answers on one port only: answer the first probe per
        # (host, transport), stay silent on the rest
        key = (host, transport)
        if key in self.answers and key not in self._answered:
            self._answered.add(key)
            return self.answers[key]
        return None


class ExplodingProber:
    """A prober that raises for one host: one bad probe must not kill the scan."""

    def __init__(self, good: Prober, *, exploding_host: str = "10.0.0.1") -> None:
        self.good = good
        self.exploding_host = exploding_host
        self.calls = 0

    def probe(
        self, host: str, *, transport: str, port: int, timeout: float
    ) -> DiscoveredMount | None:
        self.calls += 1
        if host == self.exploding_host:
            raise RuntimeError("prober bug")
        return self.good.probe(host, transport=transport, port=port, timeout=timeout)


class StubTransport(Transport):
    """In-memory transport double for LinkProber tests (no sockets)."""

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float,
        *,
        reply: bytes = b"=042507#",
        open_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._reply = reply
        self._open_error = open_error
        self._read_error = read_error
        self.sent: list[bytes] = []
        self.opened = False
        self.closed = False

    @property
    def label(self) -> str:
        return "stub"

    @property
    def is_open(self) -> bool:
        return self.opened

    def open(self) -> None:
        if self._open_error is not None:
            raise self._open_error
        self.opened = True

    def close(self) -> None:
        self.closed = True
        self.opened = False

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def read_reply(self, timeout: float | None = None) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._reply


class StubFactory:
    """TransportFactory returning StubTransports, recording what it created."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.created: list[tuple[str, str, int, float]] = []
        self.stubs: list[StubTransport] = []

    def __call__(self, host: str, transport: str, port: int, timeout: float) -> Transport:
        self.created.append((host, transport, port, timeout))
        stub = StubTransport(host, port, timeout, **self.kwargs)
        self.stubs.append(stub)
        return stub


class TestExpandSubnet:
    def test_slash29_skips_network_and_broadcast(self):
        hosts = expand_subnet("10.0.0.0/29")
        assert hosts == [f"10.0.0.{i}" for i in range(1, 7)]

    def test_slash24(self):
        hosts = expand_subnet("192.168.1.0/30")
        assert hosts == ["192.168.1.1", "192.168.1.2"]

    def test_slash32_is_the_single_address(self):
        assert expand_subnet("10.1.2.3/32") == ["10.1.2.3"]

    def test_slash31_probes_both_addresses(self):
        assert expand_subnet("10.0.0.0/31") == ["10.0.0.0", "10.0.0.1"]

    def test_host_bits_are_masked(self):
        assert expand_subnet("10.0.0.7/29") == expand_subnet("10.0.0.0/29")

    def test_invalid_subnet_raises(self):
        with pytest.raises(ValueError, match="invalid subnet"):
            expand_subnet("not-a-subnet")

    def test_too_large_subnet_raises(self):
        with pytest.raises(ValueError, match="too large"):
            expand_subnet("10.0.0.0/8")


class TestScan:
    HOSTS = expand_subnet("10.0.0.0/29")  # 6 hosts

    def test_found(self):
        prober = FakeProber({("10.0.0.4", "tcp"): make_found("10.0.0.4")})
        found = scan(self.HOSTS, prober, timeout=0.5, workers=8)
        assert found == [make_found("10.0.0.4")]
        # every host probed on tcp:4030, tcp:11882 and udp:11880, timeout passed through
        assert len(prober.calls) == len(self.HOSTS) * 3
        tcp_ports = [call[2] for call in prober.calls if call[1] == "tcp"]
        assert sorted(tcp_ports) == [4030] * len(self.HOSTS) + [11882] * len(self.HOSTS)
        assert all(call[3] == 0.5 for call in prober.calls)
        assert all(call[2] == 11880 for call in prober.calls if call[1] == "udp")

    def test_not_found(self):
        prober = FakeProber()
        assert scan(self.HOSTS, prober) == []

    def test_multiple_sorted_by_host_tcp_first(self):
        prober = FakeProber(
            {
                ("10.0.0.5", "tcp"): make_found("10.0.0.5"),
                ("10.0.0.2", "udp"): make_found("10.0.0.2", transport="udp"),
                ("10.0.0.2", "tcp"): make_found("10.0.0.2", dialect="v3", version="3.57.10"),
            }
        )
        found = scan(self.HOSTS, prober)
        assert [f.host for f in found] == ["10.0.0.2", "10.0.0.2", "10.0.0.5"]
        assert [f.transport for f in found] == ["tcp", "udp", "tcp"]
        assert found[0].dialect == "v3"

    def test_raising_prober_does_not_abort_scan(self):
        good = FakeProber({("10.0.0.3", "tcp"): make_found("10.0.0.3")})
        found = scan(self.HOSTS, ExplodingProber(good), workers=4)
        assert found == [make_found("10.0.0.3")]

    def test_empty_host_list(self):
        assert scan([], FakeProber()) == []


class TestLinkProber:
    def test_v4_reply_is_detected_with_version(self):
        factory = StubFactory(reply=b"=042507#")
        prober = LinkProber(transport_factory=factory)
        result = prober.probe("192.168.1.50", transport="tcp", port=4030, timeout=0.5)
        assert result == make_found("192.168.1.50", dialect="v4", version="4.37.7")
        assert factory.created[0] == ("192.168.1.50", "tcp", 4030, 0.5)

    def test_v3_bare_hex_reply(self):
        factory = StubFactory(reply=b"03390A#")
        prober = LinkProber(transport_factory=factory)
        result = prober.probe("192.168.1.51", transport="tcp", port=4030, timeout=0.5)
        assert result is not None
        assert result.dialect == "v3"
        assert result.version == "3.57.10"

    def test_sends_version_command_and_closes(self):
        factory = StubFactory(reply=b"=042507#")
        prober = LinkProber(transport_factory=factory)
        assert prober.probe("10.0.0.9", transport="udp", port=11880, timeout=0.2) is not None
        assert factory.stubs[0].sent == [b":V#"]
        assert factory.stubs[0].closed

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"reply": b"!0#"},  # error reply to :V#
            {"reply": b"garbage"},  # no '#' terminator
            {"reply": b"=ZZZZZZ#"},  # bad version payload
            {"open_error": LinkUnreachable("no route")},
            {"read_error": LinkTimeout("silent")},
        ],
    )
    def test_non_mount_replies_return_none(self, kwargs):
        factory = StubFactory(**kwargs)
        prober = LinkProber(transport_factory=factory)
        assert prober.probe("10.0.0.9", transport="tcp", port=4030, timeout=0.1) is None


class TestLocalSubnets:
    def test_parses_ip_json_and_skips_loopback_and_down(self, monkeypatch):
        payload = json.dumps(
            [
                {
                    "ifname": "lo",
                    "flags": ["LOOPBACK"],
                    "operstate": "UNKNOWN",
                    "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}],
                },
                {
                    "ifname": "eth0",
                    "flags": [],
                    "operstate": "UP",
                    "addr_info": [
                        {"family": "inet", "local": "192.168.1.10", "prefixlen": 24},
                        {"family": "inet6", "local": "fe80::1", "prefixlen": 64},
                    ],
                },
                {
                    "ifname": "eth1",
                    "flags": [],
                    "operstate": "DOWN",
                    "addr_info": [{"family": "inet", "local": "10.9.9.9", "prefixlen": 16}],
                },
                {
                    "ifname": "wlan0",
                    "flags": [],
                    "operstate": "UP",
                    "addr_info": [{"family": "inet", "local": "172.16.5.4", "prefixlen": 12}],
                },
            ]
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=payload, stderr=""),
        )
        assert _subnets_from_ip_json() == ["172.16.0.0/12", "192.168.1.0/24"]

    def test_ip_missing_returns_empty(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("no ip binary")

        monkeypatch.setattr(subprocess, "run", boom)
        assert _subnets_from_ip_json() == []


class TestDiscoverCli:
    @pytest.fixture
    def config_path(self, tmp_path) -> str:
        path = tmp_path / "config.toml"
        save_config(Config(site=SITE), path)
        return str(path)

    def test_discover_found_prints_endpoint(self, config_path, capsys):
        prober = FakeProber({("10.0.0.4", "tcp"): make_found("10.0.0.4")})
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29"],
            prober=prober,
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Scanning 6 host(s) on 10.0.0.0/29 (tcp:4030, tcp:11882, udp:11880" in out
        assert "Found SynScan mount: 10.0.0.4:4030 (tcp), dialect v4, firmware version 4.37.7" in out

    def test_discover_not_found(self, config_path, capsys):
        prober = FakeProber()
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29"],
            prober=prober,
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "No SynScan endpoint found." in out
        assert "Found SynScan mount" not in out

    def test_discover_multiple(self, config_path, capsys):
        prober = FakeProber(
            {
                ("10.0.0.2", "tcp"): make_found("10.0.0.2", dialect="v3", version="3.57.10"),
                ("10.0.0.5", "udp"): make_found("10.0.0.5", transport="udp"),
            }
        )
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29"],
            prober=prober,
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "10.0.0.2:4030 (tcp), dialect v3, firmware version 3.57.10" in out
        assert "10.0.0.5:11880 (udp), dialect v4, firmware version 4.37.7" in out

    def test_discover_uses_injected_subnets_when_no_flag(self, config_path, capsys):
        prober = FakeProber({("192.168.7.2", "tcp"): make_found("192.168.7.2")})
        rc = cli.main(
            ["--config", config_path, "discover"],
            prober=prober,
            subnets=["192.168.7.0/30"],
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Scanning 2 host(s) on 192.168.7.0/30" in out
        probed_hosts = {call[0] for call in prober.calls}
        assert probed_hosts == {"192.168.7.1", "192.168.7.2"}

    def test_discover_no_subnets_is_an_error(self, config_path, capsys):
        prober = FakeProber()
        rc = cli.main(["--config", config_path, "discover"], prober=prober, subnets=[])
        captured = capsys.readouterr()
        assert rc == 2
        assert "no subnets" in captured.err
        assert prober.calls == []  # nothing was scanned

    @pytest.mark.parametrize("timeout", ["0", "-1", "nan", "inf"])
    def test_discover_rejects_bad_timeout_before_scanning(self, config_path, capsys, timeout):
        prober = FakeProber()
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--timeout", timeout],
            prober=prober,
        )
        captured = capsys.readouterr()
        assert rc == 2
        assert "--timeout" in captured.err
        assert prober.calls == []

    def test_discover_rejects_bad_workers(self, config_path, capsys):
        prober = FakeProber()
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--workers", "0"],
            prober=prober,
        )
        captured = capsys.readouterr()
        assert rc == 2
        assert "--workers" in captured.err
        assert prober.calls == []

    def test_discover_rejects_bad_subnet(self, config_path, capsys):
        prober = FakeProber()
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "bogus"],
            prober=prober,
        )
        captured = capsys.readouterr()
        assert rc == 2
        assert "invalid subnet" in captured.err
        assert prober.calls == []

    def test_discover_save_persists_tcp_endpoint_and_later_commands_use_it(
        self, config_path, capsys
    ):
        prober = FakeProber({("10.0.0.4", "tcp"): make_found("10.0.0.4")})
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--save"],
            prober=prober,
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Saved to" in out
        assert "host = 10.0.0.4" in out
        assert "transport = tcp" in out
        # persisted to the config file on disk
        saved = load_config(config_path)
        assert saved.host == "10.0.0.4"
        assert saved.port == 4030
        assert saved.transport == "tcp"
        # ... and later commands load it from the config
        seen: list[Config] = []

        def factory(config: Config) -> MockMount:
            seen.append(config)
            return MockMount(site=config.site)

        rc = cli.main(["--config", config_path, "status"], mount_factory=factory)
        assert rc == 0
        capsys.readouterr()
        assert seen[0].host == "10.0.0.4"
        assert seen[0].port == 4030
        assert seen[0].transport == "tcp"

    def test_discover_save_udp_endpoint(self, config_path, capsys):
        prober = FakeProber({("10.0.0.6", "udp"): make_found("10.0.0.6", transport="udp")})
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--save"],
            prober=prober,
        )
        assert rc == 0
        capsys.readouterr()
        saved = load_config(config_path)
        assert saved.host == "10.0.0.6"
        assert saved.udp_port == 11880
        assert saved.transport == "udp"

    def test_discover_save_prefers_tcp_when_both_answer(self, config_path, capsys):
        prober = FakeProber(
            {
                ("10.0.0.4", "tcp"): make_found("10.0.0.4"),
                ("10.0.0.4", "udp"): make_found("10.0.0.4", transport="udp"),
            }
        )
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--save"],
            prober=prober,
        )
        assert rc == 0
        capsys.readouterr()
        saved = load_config(config_path)
        assert saved.transport == "tcp"
        assert saved.port == 4030

    def test_discover_save_station_mode_lan_port(self, config_path, capsys):
        class StationModeProber:
            """Answers only on tcp:11882 (station mode), like a real LAN-mode adapter."""

            def probe(self, host, *, transport, port, timeout):
                if transport == "tcp" and port == 11882 and host == "10.0.0.3":
                    return make_found("10.0.0.3", port=11882, dialect="v3", version="3.3.10")
                return None

        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--save"],
            prober=StationModeProber(),
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "10.0.0.3:11882 (tcp), dialect v3, firmware version 3.3.10" in out
        saved = load_config(config_path)
        assert saved.host == "10.0.0.3"
        assert saved.port == 11882
        assert saved.transport == "tcp"

    def test_discover_without_save_does_not_touch_config(self, config_path, capsys):
        before = load_config(config_path)
        prober = FakeProber({("10.0.0.4", "tcp"): make_found("10.0.0.4")})
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29"],
            prober=prober,
        )
        assert rc == 0
        capsys.readouterr()
        assert load_config(config_path) == before

    def test_discover_save_keeps_site_and_protocol(self, config_path, capsys):
        prober = FakeProber({("10.0.0.4", "tcp"): make_found("10.0.0.4")})
        rc = cli.main(
            ["--config", config_path, "discover", "--subnet", "10.0.0.0/29", "--save"],
            prober=prober,
        )
        assert rc == 0
        capsys.readouterr()
        saved = load_config(config_path)
        assert saved.site == SITE
        assert saved.protocol == "auto"
        assert saved.timeout == 5.0


def test_discover_listed_in_help(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "discover" in out
    assert "--save" in out
