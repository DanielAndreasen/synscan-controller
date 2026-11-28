"""MockMount tests: scriptable replies, recorded bytes, site/time push."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from synscan_controller.config import SiteConfig
from synscan_controller.link import codec
from synscan_controller.link.client import MountClient
from synscan_controller.link.errors import (
    LinkUnreachable,
    MountError,
    NotConnectedError,
)
from synscan_controller.link.mock_mount import MockMount

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")
# 2025-07-15 10:00:00 UTC == 12:00:00 local in Europe/Copenhagen (UTC+2, DST)
FIXED_NOW = datetime(2025, 7, 15, 10, 0, 0, tzinfo=UTC)


def fixed_clock() -> datetime:
    return FIXED_NOW


class TestInterface:
    def test_is_a_mount_client(self):
        assert isinstance(MockMount(), MountClient)

    def test_records_wire_bytes(self):
        mount = MockMount()
        mount.connect()
        assert mount.send("GR") == "00:00:00"
        assert mount.sent == [b":GR#"]
        assert mount.commands == ["GR"]
        assert mount.replies == [b"=00:00:00#"]

    def test_not_connected_raises(self):
        mount = MockMount()
        with pytest.raises(NotConnectedError):
            mount.send("GR")

    def test_disconnect_then_send_raises(self):
        mount = MockMount()
        mount.connect()
        mount.disconnect()
        assert not mount.is_connected
        with pytest.raises(NotConnectedError):
            mount.send("GR")

    def test_fail_open_simulates_unreachable(self):
        mount = MockMount(fail_open=LinkUnreachable("cannot reach mount"))
        with pytest.raises(LinkUnreachable):
            mount.connect()


class TestDefaultReplies:
    def test_state_defaults(self):
        mount = MockMount()
        mount.connect()
        assert mount.send("e") == "040700"
        assert mount.send("GR") == "00:00:00"
        assert mount.send("GD") == "+00*00'00"
        assert mount.send("GT") == "00003C"
        assert mount.send("t") == "2"
        assert mount.send("j") == "0"
        assert mount.send("L") == "0"

    def test_custom_state(self):
        mount = MockMount(
            version="042507",
            ra_hours=12.5,
            dec_deg=-45.5,
            tracking_rate_qas=0x3C,
            tracking_mode=3,
            alignment_stars=2,
            slewing=True,
        )
        mount.connect()
        assert mount.send("e") == "042507"
        assert mount.send("GR") == "12:30:00"
        assert mount.send("GD") == "-45*30'00"
        assert mount.send("GT") == "00003C"
        assert mount.send("t") == "3"
        assert mount.send("j") == "2"
        assert mount.send("L") == "1"

    def test_unknown_command_is_error_reply(self):
        mount = MockMount()
        mount.connect()
        with pytest.raises(MountError) as excinfo:
            mount.send("ZZ")
        assert excinfo.value.code == 0
        assert "unknown command" in str(excinfo.value)
        assert mount.replies[-1] == b"!0#"


class TestScript:
    def test_raw_reply_override(self):
        mount = MockMount(script={"GR": "=12:34:56#"})
        mount.connect()
        assert mount.send("GR") == "12:34:56"
        assert mount.replies[-1] == b"=12:34:56#"

    def test_bare_payload_override(self):
        mount = MockMount(script={"GD": "+45*12'30"})
        mount.connect()
        assert mount.send("GD") == "+45*12'30"
        assert mount.replies[-1] == b"=+45*12'30#"

    def test_error_override(self):
        mount = MockMount(script={"GR": "!4"})
        mount.connect()
        with pytest.raises(MountError) as excinfo:
            mount.send("GR")
        assert excinfo.value.code == 4
        assert "not initialized" in str(excinfo.value)

    def test_callable_override(self):
        mount = MockMount(script={"L": lambda cmd: "1"})
        mount.connect()
        assert mount.send("L") == "1"

    def test_bytes_override(self):
        mount = MockMount(script={"e": b"=042507#"})
        mount.connect()
        assert mount.send("e") == "042507"


class TestSiteTimePushOnConnect:
    def test_connect_pushes_site_and_time(self):
        mount = MockMount(site=SITE, clock=fixed_clock)
        mount.connect()
        assert mount.commands == [
            codec.cmd_set_longitude(SITE.longitude),
            codec.cmd_set_latitude(SITE.latitude),
            codec.cmd_set_timezone(SITE.utc_offset(FIXED_NOW)),
            codec.cmd_set_date(SITE.local_time(FIXED_NOW)),
            codec.cmd_set_time(SITE.local_time(FIXED_NOW)),
        ]
        # exact wire bytes went out
        assert mount.sent == [codec.encode_command(c) for c in mount.commands]
        assert codec.cmd_set_longitude(12.5683) in mount.commands
        assert "S+55*41" in mount.commands
        assert "T+02" in mount.commands  # Copenhagen DST in July
        assert "h07/15/25" in mount.commands
        assert "s12*00*00" in mount.commands

    def test_every_connect_pushes_again(self):
        mount = MockMount(site=SITE, clock=fixed_clock)
        mount.connect()
        mount.disconnect()
        mount.connect()
        assert mount.connect_count == 2
        set_cmds = [c for c in mount.commands if c[0] in "WSThs"]
        assert len(set_cmds) == 10  # 5 per connect

    def test_site_state_recorded(self):
        mount = MockMount(site=SITE, clock=fixed_clock)
        mount.connect()
        assert mount.site_state["longitude"] == "+012*34"
        assert mount.site_state["latitude"] == "+55*41"
        assert mount.site_state["timezone"] == "+02"
        assert mount.site_state["date"] == "07/15/25"
        assert mount.site_state["time"] == "12*00*00"

    def test_no_site_no_push(self):
        mount = MockMount()
        mount.connect()
        assert mount.commands == []
