"""Tests for issue #7: ``track on|off``, ``track rate sidereal|lunar|solar``,
``park``/``unpark`` — through the codec, the dialects, MockMount and the CLI
(capsys), in both the v3 (hex) and v4 (ASCII) firmware dialects.

Byte vectors are pinned from the official SynScan Serial Communication
Protocol v3.3 (SSAP-F-160414V1-EN) and INDI's synscandriver.cpp /
synscandriverlegacy.cpp:

* Set Tracking Mode ``:T chr(mode)#`` (v3.3 "Tracking Commands"; INDI
  SetTrackMode/SetTrackEnabled send the same bytes to v4 WiFi mounts);
  modes 0=off, 1=Alt/Az, 2=Equatorial, 3=PEC.  v3 acks bare ``#``, v4 ``=#``.
* v4 tracking-rate query ``:GT#`` → ``=xxxxxx#`` (6-hex quarter-arcsec/s);
  the v4 *set* ``:GTxxxxxx#`` is a documented assumption (no official source
  pins a v4 set-rate letter; INDI implements only the query).  The v3
  protocol has no tracking-rate command at all, so ``track rate`` on v3 is
  a clear error and nothing is sent.
* No park command exists in either dialect (v3.3 has none; ``:p#`` is the
  pier-side query).  ``park`` follows INDI synscandriverlegacy.cpp Park():
  ``:T chr(0)#`` then ``:b00000000,40000000#`` (Az 0°, Alt 90° home — the
  same ``b%08X,%08X`` Az/Alt goto that synscandriver.cpp GotoAzAlt uses on
  v4 WiFi mounts), then waits for arrival.  ``unpark`` re-enables tracking
  (``:T chr(mode)#``, INDI UnPark = SetTrackEnabled).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from synscan_controller import cli
from synscan_controller.config import Config, SiteConfig, save_config
from synscan_controller.link import codec
from synscan_controller.link.codec import Dialect, ProtocolError
from synscan_controller.link.mock_mount import MockMount

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")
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


def recorder():
    """A ``Send`` double: records command bodies, returns an empty payload."""
    sent: list[bytes] = []

    def send(body: bytes) -> str:
        sent.append(codec.coerce_command_body(body))
        return ""

    return sent, send


# ---------------------------------------------------------------------------
# codec: command builders and named rates
# ---------------------------------------------------------------------------


class TestTrackingCommands:
    @pytest.mark.parametrize(
        ("mode", "body"),
        [(0, b"T\x00"), (1, b"T\x01"), (2, b"T\x02"), (3, b"T\x03")],
    )
    def test_cmd_set_tracking_mode_vectors(self, mode, body):
        # SSAP-F-160414V1-EN: Set Tracking Mode = "T" & chr(mode), framed :…#
        assert codec.cmd_set_tracking_mode(mode) == body
        assert codec.encode_command(body) == b":" + body + b"#"

    @pytest.mark.parametrize("bad", [-1, 4, 2.0, "2", True, None])
    def test_cmd_set_tracking_mode_rejects_bad_mode(self, bad):
        with pytest.raises(ProtocolError, match="tracking mode"):
            codec.cmd_set_tracking_mode(bad)

    def test_named_tracking_rates_encode_to_quarter_arcsec(self):
        # rates are encoded in quarter-arcsec/s (rate * 4, per SSAP-F-160414V1-EN)
        assert codec.tracking_rate_qas("sidereal") == 60  # 15.041 * 4 = 60.164 -> 60 = 0x3C
        assert codec.tracking_rate_qas("lunar") == 59  # 14.685 * 4 = 58.74 -> 59 = 0x3B
        assert codec.tracking_rate_qas("solar") == 60  # 15.0 * 4 = 60 = 0x3C
        # sidereal and solar quantize identically at quarter-arcsec resolution
        assert codec.tracking_rate_qas("sidereal") == codec.tracking_rate_qas("solar")
        # case-insensitive
        assert codec.tracking_rate_qas(" Sidereal ") == 60

    def test_tracking_rate_qas_rejects_unknown_name(self):
        with pytest.raises(ProtocolError, match="unknown tracking rate"):
            codec.tracking_rate_qas("galactic")
        with pytest.raises(ProtocolError, match="unknown tracking rate"):
            codec.tracking_rate_qas("")

    def test_format_parse_tracking_rate_roundtrip(self):
        assert codec.format_tracking_rate(60) == "00003C"
        assert codec.format_tracking_rate(59) == "00003B"
        assert codec.parse_tracking_rate("00003B") == 59
        with pytest.raises(ProtocolError):
            codec.format_tracking_rate(0)
        with pytest.raises(ProtocolError):
            codec.format_tracking_rate(0x10000)

    @pytest.mark.parametrize("bad", ["3C", 2.5, True, None])
    def test_format_tracking_rate_rejects_non_int(self, bad):
        with pytest.raises(ProtocolError):
            codec.format_tracking_rate(bad)

    def test_cmd_set_tracking_rate_v4(self):
        assert codec.cmd_set_tracking_rate_v4(60) == b"GT00003C"
        assert codec.cmd_set_tracking_rate_v4(59) == b"GT00003B"
        with pytest.raises(ProtocolError):
            codec.cmd_set_tracking_rate_v4(0)

    def test_cmd_goto_azm_alt_home_vector(self):
        # INDI synscandriverlegacy.cpp Park(): "b00000000,40000000" (Az 0, Alt 90)
        assert codec.cmd_goto_azm_alt(0.0, 90.0) == b"b00000000,40000000"
        assert codec.cmd_park_position() == b"b00000000,40000000"
        # 32-bit hex fractions of a revolution: Az 180 -> 0x80000000, Alt -90 -> 0xC0000000
        assert codec.cmd_goto_azm_alt(180.0, -90.0) == b"b80000000,C0000000"
        assert codec.cmd_goto_azm_alt(360.0, 0.0) == b"b00000000,00000000"

    def test_cmd_goto_azm_alt_rejects_out_of_range(self):
        with pytest.raises(ProtocolError):
            codec.cmd_goto_azm_alt(-1.0, 0.0)
        with pytest.raises(ProtocolError):
            codec.cmd_goto_azm_alt(361.0, 0.0)
        with pytest.raises(ProtocolError):
            codec.cmd_goto_azm_alt(0.0, 91.0)

    def test_parse_azm_alt_hex_roundtrip(self):
        assert codec.parse_azm_alt_hex("00000000,40000000") == (0.0, 90.0)
        assert codec.parse_azm_alt_hex("80000000,C0000000") == (180.0, -90.0)
        with pytest.raises(ProtocolError):
            codec.parse_azm_alt_hex("ZZZZZZZZ,00000000")


class TestDialectTracking:
    def test_v3_set_tracking_mode_sends_T_chr_mode(self):
        sent, send = recorder()
        codec.DIALECTS[Dialect.V3].set_tracking_mode(send, 2)
        assert sent == [b"T\x02"]

    def test_v3_has_no_tracking_rate_command(self):
        sent, send = recorder()
        with pytest.raises(ProtocolError, match="v3 protocol has no tracking-rate"):
            codec.DIALECTS[Dialect.V3].set_tracking_rate(send, 60)
        assert sent == []  # nothing is sent

    def test_v4_set_tracking_rate_sends_GT_hex(self):
        sent, send = recorder()
        codec.DIALECTS[Dialect.V4].set_tracking_rate(send, 59)
        assert sent == [b"GT00003B"]

    @pytest.mark.parametrize("dialect", [Dialect.V3, Dialect.V4])
    def test_park_sends_stop_tracking_then_home_goto(self, dialect):
        # INDI synscandriverlegacy.cpp Park(): T+chr(0), then b00000000,40000000
        sent, send = recorder()
        codec.DIALECTS[dialect].park(send)
        assert sent == [b"T\x00", b"b00000000,40000000"]

    @pytest.mark.parametrize("dialect", [Dialect.V3, Dialect.V4])
    def test_unpark_reenables_tracking_mode(self, dialect):
        sent, send = recorder()
        codec.DIALECTS[dialect].unpark(send, 2)
        assert sent == [b"T\x02"]


# ---------------------------------------------------------------------------
# client (MockMount): tracking + park round-trips, both firmwares
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("firmware", ["v3", "v4"])
class TestClientTrack:
    def test_track_off_sends_T_chr0_and_updates_state(self, firmware):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=2)
        mount.connect()
        mount.track_off()
        assert codec.cmd_set_tracking_mode(0) in mount.commands
        assert mount.tracking_mode == 0
        assert mount.get_tracking_mode() == 0

    def test_track_on_reasserts_current_mode(self, firmware):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=1)
        mount.connect()
        mode = mount.track_on()
        assert mode == 1
        # query :t# first, then :T chr(1)
        i = mount.commands.index(codec.cmd_set_tracking_mode(1))
        assert mount.commands[i - 1] == codec.V3_CMD_TRACKING_MODE
        assert mount.tracking_mode == 1

    def test_track_on_from_off_defaults_to_equatorial(self, firmware):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=0)
        mount.connect()
        mode = mount.track_on()
        assert mode == 2  # DEFAULT_TRACKING_MODE: equatorial
        assert codec.cmd_set_tracking_mode(2) in mount.commands
        assert mount.tracking_mode == 2

    def test_track_acks_follow_firmware_framing(self, firmware):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=2)
        mount.connect()
        mount.track_off()
        i = mount.commands.index(codec.cmd_set_tracking_mode(0))
        assert mount.replies[i] == (b"#" if firmware == "v3" else b"=#")


class TestClientTrackRate:
    def test_v4_set_tracking_rate_updates_mock_state(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", tracking_rate_qas=60)
        mount.connect()
        qas = mount.set_tracking_rate("lunar")
        assert qas == 59
        assert b"GT00003B" in mount.commands
        assert mount.tracking_rate_qas == 59
        assert mount.get_tracking_rate_qas() == 59  # :GT# query round-trips

    @pytest.mark.parametrize(
        ("name", "body"),
        [("sidereal", b"GT00003C"), ("lunar", b"GT00003B"), ("solar", b"GT00003C")],
    )
    def test_v4_named_rates_wire_bytes(self, name, body):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4")
        mount.connect()
        mount.set_tracking_rate(name)
        assert body in mount.commands

    def test_v3_set_tracking_rate_raises_and_sends_nothing(self):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware="v3", version="03390A"
        )
        mount.connect()
        sent_before = list(mount.commands)
        with pytest.raises(ProtocolError, match="v3 protocol has no tracking-rate"):
            mount.set_tracking_rate("sidereal")
        assert mount.commands == sent_before

    def test_unknown_rate_name_raises_before_any_wire(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4")
        mount.connect()
        sent_before = list(mount.commands)
        with pytest.raises(ProtocolError, match="unknown tracking rate"):
            mount.set_tracking_rate("warp")
        assert mount.commands == sent_before


@pytest.mark.parametrize("firmware", ["v3", "v4"])
class TestClientPark:
    def test_park_round_trip_through_mock(self, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=2, slew_polls=0
        )
        mount.connect()
        assert mount.get_status().parked is None  # no parked query: unknown until parked
        status = mount.park(poll_interval=0, timeout=10)
        # wire: :T chr(0)# then :b00000000,40000000# (INDI legacy Park vector)
        i = mount.commands.index(codec.cmd_set_tracking_mode(0))
        assert mount.commands[i : i + 2] == [
            codec.cmd_set_tracking_mode(0),
            codec.cmd_park_position(),
        ]
        # acks follow the firmware framing
        expected_ack = b"#" if firmware == "v3" else b"=#"
        assert mount.replies[i : i + 2] == [expected_ack, expected_ack]
        # state updated: tracking off, parked
        assert mount.tracking_mode == 0
        assert mount.parked is True
        assert status.parked is True
        assert mount.get_status().parked is True

    def test_unpark_round_trip_through_mock(self, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=2, slew_polls=0
        )
        mount.connect()
        mount.park(poll_interval=0, timeout=10)
        assert mount.parked is True
        mode = mount.unpark()
        assert mode == 2
        assert codec.cmd_set_tracking_mode(2) in mount.commands
        assert mount.tracking_mode == 2
        assert mount.parked is False
        assert mount.get_status().parked is False

    def test_park_waits_for_arrival(self, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, tracking_mode=2, slew_polls=3
        )
        mount.connect()
        mount.park(poll_interval=0, timeout=10)
        assert not mount.slewing  # arrival was awaited, not just commanded
        assert mount.parked is True


# ---------------------------------------------------------------------------
# CLI: track / park / unpark / status through capsys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("firmware", ["v3", "v4"])
class TestCliTrackOnOff:
    def test_track_off(self, config_path, capsys, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, version="03390A", tracking_mode=2
        )
        factory = make_factory(mount)
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        capsys.readouterr()
        rc = cli.main(["--config", config_path, "track", "off"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Tracking off" in out
        assert "Tracking:  off (mode 0)" in out
        assert codec.encode_command(codec.cmd_set_tracking_mode(0)) in mount.sent
        assert mount.tracking_mode == 0
        # status reflects it
        rc = cli.main(["--config", config_path, "status"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Tracking:  off (mode 0)" in out

    def test_track_on_from_off_enables_equatorial(self, config_path, capsys, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, version="03390A", tracking_mode=0
        )
        factory = make_factory(mount)
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        capsys.readouterr()
        rc = cli.main(["--config", config_path, "track", "on"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Tracking on" in out
        assert "Tracking:  equatorial (mode 2)" in out
        # queried :t# first, then set :T chr(2)#
        i = mount.commands.index(codec.cmd_set_tracking_mode(2))
        assert mount.commands[i - 1] == codec.V3_CMD_TRACKING_MODE
        assert mount.tracking_mode == 2


class TestCliTrackRate:
    def test_track_rate_lunar_v4(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", tracking_rate_qas=60)
        factory = make_factory(mount)
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        capsys.readouterr()
        rc = cli.main(
            ["--config", config_path, "track", "rate", "lunar"], mount_factory=factory
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "lunar" in out
        assert "59 quarter-arcsec/s" in out
        assert b":GT00003B#" in mount.sent
        assert mount.tracking_rate_qas == 59
        # status reflects the new rate
        rc = cli.main(["--config", config_path, "status"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "14.750 arcsec/s (59 quarter-arcsec/s)" in out

    @pytest.mark.parametrize(
        ("name", "wire"),
        [("sidereal", b":GT00003C#"), ("lunar", b":GT00003B#"), ("solar", b":GT00003C#")],
    )
    def test_track_rate_named_rates_v4_wire_bytes(self, config_path, capsys, name, wire):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4")
        rc = cli.main(
            ["--config", config_path, "track", "rate", name],
            mount_factory=make_factory(mount),
        )
        assert rc == 0
        capsys.readouterr()
        assert wire in mount.sent

    def test_track_rate_unknown_name_rejected_before_connect(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock)
        rc = cli.main(
            ["--config", config_path, "track", "rate", "warp"],
            mount_factory=make_factory(mount),
        )
        captured = capsys.readouterr()
        assert rc == 2
        assert "unknown tracking rate" in captured.err
        assert "sidereal" in captured.err
        assert captured.out == ""
        assert mount.sent == []  # not even the connect handshake was sent
        assert mount.connect_count == 0

    def test_track_rate_on_v3_is_a_clear_error(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v3", version="03390A")
        rc = cli.main(
            ["--config", config_path, "track", "rate", "sidereal"],
            mount_factory=make_factory(mount),
        )
        captured = capsys.readouterr()
        assert rc == 2
        assert "v3 protocol has no tracking-rate" in captured.err
        # the rate command itself was never sent (only the connect handshake)
        assert not any(c.startswith(b"GT") for c in mount.commands)


@pytest.mark.parametrize("firmware", ["v3", "v4"])
class TestCliParkUnpark:
    def test_park_then_status_then_unpark_round_trip(self, config_path, capsys, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, version="03390A",
            tracking_mode=2, slew_polls=0,
        )
        factory = make_factory(mount)
        assert cli.main(["--config", config_path, "connect"], mount_factory=factory) == 0
        capsys.readouterr()

        # fresh status: no parked-state query exists -> reported clearly
        rc = cli.main(["--config", config_path, "status"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Parked:    unknown" in out

        # park: :T chr(0)# then :b00000000,40000000#, acks per dialect
        rc = cli.main(
            ["--config", config_path, "park"],
            mount_factory=factory,
            slew_poll_interval=0,
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Parked" in out
        i = mount.sent.index(codec.encode_command(codec.cmd_set_tracking_mode(0)))
        assert mount.sent[i : i + 2] == [
            b":T\x00#",
            b":b00000000,40000000#",
        ]
        expected_ack = b"#" if firmware == "v3" else b"=#"
        assert mount.replies[i : i + 2] == [expected_ack, expected_ack]
        assert mount.parked is True
        assert mount.tracking_mode == 0

        # status reflects parked + tracking off
        rc = cli.main(["--config", config_path, "status"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Parked:    yes" in out
        assert "Tracking:  off (mode 0)" in out

        # unpark: re-enable tracking at the (default) mode
        rc = cli.main(["--config", config_path, "unpark"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Unparked" in out
        assert codec.encode_command(codec.cmd_set_tracking_mode(2)) in mount.sent
        assert mount.parked is False
        assert mount.tracking_mode == 2

        rc = cli.main(["--config", config_path, "status"], mount_factory=factory)
        out = capsys.readouterr().out
        assert rc == 0
        assert "Parked:    no" in out
        assert "Tracking:  equatorial (mode 2)" in out

    def test_park_reports_arrival(self, config_path, capsys, firmware):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware=firmware, version="03390A",
            tracking_mode=2, slew_polls=2,
        )
        rc = cli.main(
            ["--config", config_path, "park"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
        )
        capsys.readouterr()
        assert rc == 0
        assert not mount.slewing  # park waited for arrival
        assert mount.parked is True
