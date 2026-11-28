"""CLI tests: connect/disconnect/status/raw through an injected MockMount, via capsys."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from synscan_controller import cli
from synscan_controller.config import Config, SiteConfig, save_config
from synscan_controller.link import codec
from synscan_controller.link.errors import LinkUnreachable
from synscan_controller.link.mock_mount import MockMount

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")
# 2025-07-15 10:00 UTC == 12:00 local (CEST, UTC+2)
FIXED_NOW = datetime(2025, 7, 15, 10, 0, 0, tzinfo=UTC)


def fixed_clock() -> datetime:
    return FIXED_NOW


@pytest.fixture
def config_path(tmp_path) -> str:
    path = tmp_path / "config.toml"
    save_config(Config(site=SITE), path)
    return str(path)


def make_factory(mount: MockMount):
    return lambda config: mount


class TestConnect:
    def test_connect_prints_version_and_pushes_site(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, version="042507")
        rc = cli.main(["--config", config_path, "connect"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert "Connected: mock://mount" in out
        assert "Protocol:  v4 (auto-detected)" in out
        assert "Mount version: 4.37.7" in out
        assert "Site pushed: lat 55.6761, lon 12.5683" in out
        assert "UTC+02:00" in out
        assert "Local time pushed: 2025-07-15 12:00:00" in out
        # :V# autodetect first, then site/time on every connect, exact wire bytes
        assert mount.sent[0] == b":V#"
        assert codec.encode_command("W+012*34") in mount.sent
        assert codec.encode_command("S+55*41") in mount.sent
        assert codec.encode_command("T+02") in mount.sent
        assert codec.encode_command("h07/15/25") in mount.sent
        assert codec.encode_command("s12*00*00") in mount.sent

    def test_connect_v3_firmware_autodetects_and_pushes_binary(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v3", version="03390A")
        rc = cli.main(["--config", config_path, "connect"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert "Protocol:  v3 (auto-detected)" in out
        assert "Mount version: 3.57.10" in out
        assert mount.sent[0] == b":V#"
        assert mount.replies[0] == b"03390A#"  # bare hex reply -> v3
        # site/time pushed as v3 binary :W/:H (Copenhagen, E flag = 0)
        assert codec.encode_command(codec.cmd_set_location_v3(55.6761, 12.5683)) in mount.sent
        assert codec.encode_command(bytes([0x48, 12, 0, 0, 7, 15, 25, 2, 0])) in mount.sent

    def test_connect_forced_protocol_from_config(self, tmp_path, capsys):
        path = tmp_path / "cfg.toml"
        save_config(Config(site=SITE, protocol="v3"), path)
        # factory builds the mount from the config, like build_client does
        mounts: list[MockMount] = []

        def factory(config: Config) -> MockMount:
            mount = MockMount(
                site=config.site,
                clock=fixed_clock,
                firmware="v3",
                version="03390A",
                protocol=config.protocol,
            )
            mounts.append(mount)
            return mount

        rc = cli.main(["--config", str(path), "connect"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Protocol:  v3 (forced by config)" in out
        mount = mounts[0]
        assert mount.protocol == "v3"
        # forced: no :V# autodetect round-trip; binary :W goes first
        assert mount.commands[0] == codec.cmd_set_location_v3(55.6761, 12.5683)

    def test_connect_twice_reuses_session(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock)
        factory = make_factory(mount)
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        out = capsys.readouterr().out
        assert "Already connected" in out
        assert mount.connect_count == 1

    def test_connect_unreachable_is_clear_error(self, config_path, capsys):
        mount = MockMount(site=SITE, fail_open=LinkUnreachable("cannot reach mount at tcp://192.168.4.1:4030"))
        rc = cli.main(["--config", config_path, "connect"], mount_factory=make_factory(mount))
        captured = capsys.readouterr()
        assert rc == 1
        assert "link error" in captured.err
        assert "cannot reach mount" in captured.err
        assert captured.out == ""


class TestDisconnect:
    def test_disconnect_after_connect(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock)
        factory = make_factory(mount)
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        assert cli.main(["--config", config_path, "disconnect"], mount_factory=factory) == 0
        out = capsys.readouterr().out
        assert "Disconnected: mock://mount" in out
        assert not mount.is_connected

    def test_disconnect_when_not_connected(self, config_path, capsys):
        rc = cli.main(["--config", config_path, "disconnect"], mount_factory=lambda config: MockMount())
        out = capsys.readouterr().out
        assert rc == 1
        assert "Not connected." in out


class TestStatus:
    def test_status_prints_parsed_state(self, config_path, capsys):
        mount = MockMount(
            site=SITE,
            clock=fixed_clock,
            ra_hours=12.5,
            dec_deg=45.5,
            tracking_mode=2,
            tracking_rate_qas=60,
            alignment_stars=3,
            slewing=False,
        )
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert "RA:        12:30:00 (12.5000 h)" in out
        assert "Dec:       +45*30'00 (45.5000 deg)" in out
        assert "Protocol:  v4" in out
        assert "Tracking:  equatorial (mode 2), 15.000 arcsec/s (60 quarter-arcsec/s)" in out
        assert "Alignment: 3-star aligned" in out
        assert "Slewing:   no" in out

    def test_status_v3_firmware(self, config_path, capsys):
        mount = MockMount(
            site=SITE,
            clock=fixed_clock,
            firmware="v3",
            version="03390A",
            ra_hours=0.0,
            dec_deg=0.0,
            tracking_mode=2,
            alignment_stars=1,
            slewing=False,
        )
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert "Protocol:  v3" in out
        assert "RA:        00:00:00 (0.0000 h)" in out
        assert "Tracking:  equatorial (mode 2), n/a (v3 protocol has no tracking-rate query)" in out
        assert "Alignment: 1-star aligned" in out
        assert "Slewing:   no" in out

    def test_status_slewing_and_not_aligned(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, slewing=True, alignment_stars=0)
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert "Slewing:   yes" in out
        assert "Alignment: not aligned" in out

    def test_status_auto_connects_and_disconnects(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock)
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        assert rc == 0
        capsys.readouterr()
        # status connected (pushing site/time) then closed the one-shot link
        assert mount.connect_count == 1
        assert not mount.is_connected
        assert any(c.startswith(b"W") for c in mount.commands)


class TestRaw:
    def test_raw_with_delimiters(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, ra_hours=12 + 34 / 60 + 56 / 3600)
        rc = cli.main(["--config", config_path, "raw", ":GR#"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert out.strip() == "=12:34:56#"
        assert mount.sent[-1] == b":GR#"

    def test_raw_without_delimiters(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock)
        rc = cli.main(["--config", config_path, "raw", "L"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert out.strip() == "=0#"

    def test_raw_error_reply(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, script={"ZZ": "!0"})
        rc = cli.main(["--config", config_path, "raw", ":ZZ#"], mount_factory=make_factory(mount))
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out.strip() == "!0#"
        assert "mount error !0: unknown command" in captured.err

    def test_raw_empty_command_rejected(self, config_path, capsys):
        rc = cli.main(["--config", config_path, "raw", ":#"], mount_factory=lambda config: MockMount())
        captured = capsys.readouterr()
        assert rc == 2
        assert "empty raw command" in captured.err


class TestConfigErrors:
    def test_bad_config_path(self, tmp_path, capsys):
        bad = tmp_path / "bad.toml"
        bad.write_text('transport = "nope"\n', encoding="utf-8")
        rc = cli.main(["--config", str(bad), "status"], mount_factory=lambda config: MockMount())
        captured = capsys.readouterr()
        assert rc == 2
        assert "config error" in captured.err

    def test_invalid_protocol_value(self, tmp_path, capsys):
        bad = tmp_path / "bad.toml"
        bad.write_text('protocol = "v9"\n', encoding="utf-8")
        rc = cli.main(["--config", str(bad), "status"], mount_factory=lambda config: MockMount())
        captured = capsys.readouterr()
        assert rc == 2
        assert "protocol" in captured.err

    def test_default_config_used_when_no_flag(self, capsys):
        # no --config: loads/creates the default under the isolated XDG home
        mount = MockMount(clock=fixed_clock)
        rc = cli.main(["connect"], mount_factory=make_factory(mount))
        out = capsys.readouterr().out
        assert rc == 0
        assert "Connected: mock://mount" in out


def test_help_still_works(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "usage: synscan-controller" in out
    for cmd in ("connect", "disconnect", "status", "raw"):
        assert cmd in out
