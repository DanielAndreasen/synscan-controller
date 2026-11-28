"""Tests for ``align``: bright-star selection, the per-dialect sync command
(codec + MockMount), and the CLI align procedure (slew -> user confirm ->
sync -> next star) including abort and status, all through MockMount + capsys.

Sync command letters (verified against the protocol docs, not guessed):

* v3 hex dialect (SSAP-F-160414V1-EN "SynScan Serial Communication Protocol
  3.3", Sync Commands): ``:sXXXXXXXX,XXXXXXXX#`` — Sync *precise* RA/DEC,
  same payload format as the precise GOTO ``:r...#``, acked with a bare ``#``.
* v4 ASCII dialect (SynScan App Protocol / SynScanMobile Command Set):
  ``:SrHH:MM:SS#`` + ``:Sd±DD*MM'SS#`` + ``:CM#`` — sync to the staged target,
  reply ``=0#`` on success.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from synscan_controller import align, cli
from synscan_controller.config import Config, SiteConfig, save_config
from synscan_controller.link import codec
from synscan_controller.link.codec import Dialect
from synscan_controller.link.mock_mount import MockMount

SITE = SiteConfig(latitude=55.6761, longitude=12.5683, timezone="Europe/Copenhagen")
# 2025-07-15 10:00 UTC -> LST ~6.4 h at Copenhagen; best stars: Capella, Polaris, Procyon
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


def answers(*vals: str):
    """An ``input`` replacement feeding the given answers, then EOF."""
    it = iter(vals)

    def _input(prompt: str = "") -> str:
        try:
            return next(it)
        except StopIteration as e:
            raise EOFError from e

    return _input


def raising(exc: BaseException):
    def _input(prompt: str = "") -> str:
        raise exc

    return _input


class TestStarSelection:
    def test_gmst_at_j2000_epoch(self):
        # GMST at 2000-01-01 12:00 UTC is 280.46061837 deg = 18.6974 h
        assert align.gmst_hours(datetime(2000, 1, 1, 12, 0, tzinfo=UTC)) == pytest.approx(
            18.6974, abs=1e-3
        )

    def test_lst_adds_east_longitude(self):
        now = datetime(2000, 1, 1, 12, 0, tzinfo=UTC)
        assert align.local_sidereal_time_hours(now, longitude_east=15.0) == pytest.approx(
            align.gmst_hours(now) + 1.0
        )
        assert align.local_sidereal_time_hours(now, longitude_east=-15.0) == pytest.approx(
            align.gmst_hours(now) - 1.0
        )

    def test_altitude_zenith_and_horizon(self):
        # a star on the meridian at dec == latitude culminates at the zenith
        assert align.altitude_deg(
            ra_hours=10.0, dec_deg=55.6761, lst_hours=10.0, latitude_deg=55.6761
        ) == pytest.approx(90.0, abs=1e-6)
        # the antipode (HA = 12 h, dec = -latitude) is at the nadir
        assert align.altitude_deg(
            ra_hours=22.0, dec_deg=-55.6761, lst_hours=10.0, latitude_deg=55.6761
        ) == pytest.approx(-90.0, abs=1e-6)

    def test_select_three_stars_picks_bright_up_stars(self):
        stars = align.select_alignment_stars(
            3, now_utc=FIXED_NOW, latitude=SITE.latitude, longitude_east=SITE.longitude
        )
        assert [s.name for s in stars] == ["Capella", "Polaris", "Procyon"]
        lst = align.local_sidereal_time_hours(FIXED_NOW, longitude_east=SITE.longitude)
        alts = [
            align.altitude_deg(
                ra_hours=s.ra_hours, dec_deg=s.dec_deg, lst_hours=lst, latitude_deg=SITE.latitude
            )
            for s in stars
        ]
        # all picked stars are actually up, highest first
        assert all(a >= align.MIN_ALTITUDE_DEG for a in alts)
        assert alts == sorted(alts, reverse=True)
        # ... and spread across the sky (RA separation)
        for i, a in enumerate(stars):
            for b in stars[i + 1 :]:
                assert align.ra_separation_hours(a.ra_hours, b.ra_hours) >= (
                    align.MIN_RA_SEPARATION_HOURS
                )

    def test_select_depends_on_sidereal_time(self):
        later = FIXED_NOW.replace(hour=22)
        stars = align.select_alignment_stars(
            3, now_utc=later, latitude=SITE.latitude, longitude_east=SITE.longitude
        )
        assert [s.name for s in stars] == ["Vega", "Deneb", "Polaris"]

    def test_select_one_star(self):
        stars = align.select_alignment_stars(
            1, now_utc=FIXED_NOW, latitude=SITE.latitude, longitude_east=SITE.longitude
        )
        assert [s.name for s in stars] == ["Capella"]

    def test_select_rejects_bad_count(self):
        with pytest.raises(ValueError, match="count"):
            align.select_alignment_stars(
                0, now_utc=FIXED_NOW, latitude=SITE.latitude, longitude_east=SITE.longitude
            )

    def test_catalog_is_j2000_bright_stars(self):
        names = {s.name for s in align.BRIGHT_STARS}
        assert {"Vega", "Altair", "Deneb", "Arcturus", "Capella", "Betelgeuse"} <= names
        for s in align.BRIGHT_STARS:
            assert 0 <= s.ra_hours < 24
            assert -90 <= s.dec_deg <= 90


class TestCodecSync:
    def test_cmd_sync_v3_precise_bytes(self):
        # same payload layout as the precise GOTO :rXXXXXXXX,XXXXXXXX#
        assert codec.cmd_sync_v3(12, 0) == b"s80000000,00000000"
        assert codec.cmd_sync_v3(0, -45.5) == b"s" + codec.format_ra_dec_hex_precise(0, -45.5).encode()

    def test_cmd_sync_v3_validates_coordinates(self):
        with pytest.raises(codec.ProtocolError):
            codec.cmd_sync_v3(25, 0)
        with pytest.raises(codec.ProtocolError):
            codec.cmd_sync_v3(12, 91)

    def test_v3_dialect_sync_sends_single_precise_sync_command(self):
        sent: list[bytes] = []
        codec.DIALECTS[Dialect.V3].sync_target(
            lambda cmd: sent.append(cmd) or "", ra_hours=12.5, dec_deg=45.5
        )
        assert sent == [codec.cmd_sync_v3(12.5, 45.5)]

    def test_v4_dialect_sync_stages_target_then_cm(self):
        sent: list[bytes] = []
        codec.DIALECTS[Dialect.V4].sync_target(
            lambda cmd: sent.append(cmd) or "0", ra_hours=12.5, dec_deg=45.5
        )
        assert sent == [
            codec.cmd_set_target_ra_v4(12.5),
            codec.cmd_set_target_dec_v4(45.5),
            codec.V4_CMD_SYNC,
        ]

    def test_v4_sync_refused_by_mount_raises(self):
        def send(cmd: bytes) -> str:
            return "1" if cmd == codec.V4_CMD_SYNC else ""

        with pytest.raises(codec.ProtocolError, match="refused"):
            codec.DIALECTS[Dialect.V4].sync_target(
                send, ra_hours=12.5, dec_deg=45.5
            )


class TestMockMountSync:
    def test_v4_sync_via_cm_after_staging(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4")
        mount.connect()
        mount.sync(18.6156, 38.7836)  # Vega
        assert codec.encode_command(b"CM") in mount.sent
        # v4 sync stages via ASCII :Sr/:Sd, so the recorded target is rounded
        # to whole arcseconds
        ra, dec = mount.syncs[0]
        assert ra == pytest.approx(18.6156, abs=1e-3)
        assert dec == pytest.approx(38.7836, abs=1e-3)
        assert mount.alignment_stars == 1
        assert mount.get_alignment_stars() == 1

    def test_v3_sync_via_precise_hex_command(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v3", version="03390A")
        mount.connect()
        mount.sync(12, 0)
        assert codec.encode_command(codec.cmd_sync_v3(12, 0)) in mount.sent
        assert mount.sent[-1] == b":s80000000,00000000#"
        assert mount.syncs == [(12.0, 0.0)]
        assert mount.alignment_stars == 1
        # v3 :J# only reports aligned(1)/not(0)
        assert mount.get_alignment_stars() == 1

    def test_each_sync_adds_one_alignment_star_capped_at_three(self):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4")
        mount.connect()
        for i in range(4):
            mount.sync(float(i), 0.0)
        assert mount.alignment_stars == 3
        assert len(mount.syncs) == 4


class TestAlignCli:
    def test_align_3_star_v4_full_procedure(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", slew_polls=1)
        rc = cli.main(
            ["--config", config_path, "align", "3"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
            input_fn=answers("", "", ""),
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Starting 3-star alignment (v4 protocol)." in out
        # slew to each star (goto :MS#), user confirm, sync (:CM#), next star
        assert mount.commands.count(b"MS") == 3
        assert mount.commands.count(b"CM") == 3
        assert out.count("Synced on") == 3
        for name in ("Capella", "Polaris", "Procyon"):
            assert f"Slewing to {name}" in out
            assert f"Synced on {name}" in out
        assert "Alignment complete" in out
        assert "3-star aligned" in out
        # wire order per star: ... :MS# (goto) ... :CM# (sync) ... next :MS#
        sent = mount.sent
        first_ms = sent.index(b":MS#")
        first_cm = sent.index(b":CM#")
        second_ms = sent.index(b":MS#", first_ms + 1)
        assert first_ms < first_cm < second_ms
        # the sync targets are the selected stars
        stars = align.select_alignment_stars(
            3, now_utc=FIXED_NOW, latitude=SITE.latitude, longitude_east=SITE.longitude
        )
        assert len(mount.syncs) == 3
        for (ra, dec), star in zip(mount.syncs, stars):
            # v4 :Sr/:Sd staging rounds to whole arcseconds
            assert ra == pytest.approx(star.ra_hours, abs=1e-3)
            assert dec == pytest.approx(star.dec_deg, abs=1e-3)
        # status afterwards reflects aligned
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        assert rc == 0
        assert "Alignment: 3-star aligned" in capsys.readouterr().out

    def test_align_1_star_v3_uses_precise_hex_sync(self, config_path, capsys):
        mount = MockMount(
            site=SITE, clock=fixed_clock, firmware="v3", version="03390A", slew_polls=1
        )
        rc = cli.main(
            ["--config", config_path, "align", "1"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
            input_fn=answers("y"),
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "Starting 1-star alignment (v3 protocol)." in out
        assert "Slewing to Capella" in out
        assert "Synced on Capella" in out
        # v3 wire: one precise goto :r...# and one precise sync :s...#
        assert sum(1 for c in mount.commands if c.startswith(b"r") and len(c) == 18) == 1
        star = align.select_alignment_stars(
            1, now_utc=FIXED_NOW, latitude=SITE.latitude, longitude_east=SITE.longitude
        )[0]
        assert codec.encode_command(codec.cmd_sync_v3(star.ra_hours, star.dec_deg)) in mount.sent
        assert mount.alignment_stars == 1
        # v3 :J# reports aligned/not-aligned only -> status shows 1-star aligned
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        assert rc == 0
        assert "Alignment: 1-star aligned" in capsys.readouterr().out

    def test_align_2_star_v4(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", slew_polls=0)
        rc = cli.main(
            ["--config", config_path, "align", "2"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
            input_fn=answers("", ""),
        )
        assert rc == 0
        assert mount.commands.count(b"CM") == 2
        assert mount.alignment_stars == 2
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        assert rc == 0
        assert "Alignment: 2-star aligned" in capsys.readouterr().out

    def test_abort_with_q_mid_alignment_leaves_clear_state(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", slew_polls=0)
        rc = cli.main(
            ["--config", config_path, "align", "3"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
            input_fn=answers("", "q"),  # confirm star 1, abort at star 2 prompt
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "Alignment aborted" in out
        assert "1 of 3" in out
        # one star synced, the second slew happened but no sync was sent for it
        assert mount.commands.count(b"CM") == 1
        assert mount.commands.count(b"MS") == 2
        assert mount.alignment_stars == 1
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        assert rc == 0
        assert "Alignment: 1-star aligned" in capsys.readouterr().out

    def test_abort_with_ctrl_c_mid_alignment(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", slew_polls=0)
        rc = cli.main(
            ["--config", config_path, "align", "2"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
            input_fn=raising(KeyboardInterrupt()),
        )
        captured = capsys.readouterr()
        assert rc == 130
        assert "aborted" in captured.err
        assert mount.commands.count(b"CM") == 0
        assert mount.alignment_stars == 0
        rc = cli.main(["--config", config_path, "status"], mount_factory=make_factory(mount))
        assert rc == 0
        assert "Alignment: not aligned" in capsys.readouterr().out

    def test_abort_on_eof_at_prompt(self, config_path, capsys):
        mount = MockMount(site=SITE, clock=fixed_clock, firmware="v4", slew_polls=0)
        rc = cli.main(
            ["--config", config_path, "align", "1"],
            mount_factory=make_factory(mount),
            slew_poll_interval=0,
            input_fn=raising(EOFError()),
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "Alignment aborted" in out
        assert mount.alignment_stars == 0

    @pytest.mark.parametrize("count", ["0", "4", "x"])
    def test_align_rejects_invalid_star_count(self, config_path, capsys, count):
        mount = MockMount(site=SITE, clock=fixed_clock)
        with pytest.raises(SystemExit) as excinfo:
            cli.main(
                ["--config", config_path, "align", count],
                mount_factory=make_factory(mount),
            )
        assert excinfo.value.code == 2
        assert mount.sent == []  # argparse rejects before anything is sent
