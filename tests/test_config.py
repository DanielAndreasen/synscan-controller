"""Config tests: default creation, roundtrip, validation, timezone math."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from synscan_controller.config import (
    Config,
    ConfigError,
    SiteConfig,
    default_config_path,
    load_config,
    render_toml,
    save_config,
)


class TestLoadConfig:
    def test_creates_default_file(self, tmp_path):
        path = default_config_path()
        assert not path.exists()
        config = load_config()
        assert path.exists()
        assert path == tmp_path / "xdg" / "synscan-controller" / "config.toml"
        assert config.host == "192.168.4.1"
        assert config.port == 4030
        assert config.udp_port == 11880
        assert config.transport == "auto"
        assert config.protocol == "auto"
        assert config.timeout == 5.0
        assert isinstance(config.site, SiteConfig)

    def test_roundtrip(self, tmp_path):
        path = tmp_path / "my.toml"
        config = Config(
            host="10.0.0.5",
            port=4031,
            udp_port=11881,
            transport="udp",
            protocol="v3",
            timeout=2.5,
            site=SiteConfig(latitude=-33.8688, longitude=151.2093, timezone="Australia/Sydney"),
        )
        save_config(config, path)
        loaded = load_config(path)
        assert loaded == config
        assert loaded.protocol == "v3"

    def test_env_var_path(self, tmp_path, monkeypatch):
        path = tmp_path / "env.toml"
        save_config(Config(host="1.2.3.4"), path)
        monkeypatch.setenv("SYNSCAN_CONTROLLER_CONFIG", str(path))
        assert load_config().host == "1.2.3.4"

    def test_explicit_path_wins_over_env(self, tmp_path, monkeypatch):
        env_path = tmp_path / "env.toml"
        save_config(Config(host="9.9.9.9"), env_path)
        monkeypatch.setenv("SYNSCAN_CONTROLLER_CONFIG", str(env_path))
        other = tmp_path / "other.toml"
        save_config(Config(host="8.8.8.8"), other)
        assert load_config(other).host == "8.8.8.8"

    def test_invalid_toml(self, tmp_path):
        path = tmp_path / "bad.toml"
        path.write_text("not = [valid", encoding="utf-8")
        with pytest.raises(ConfigError, match="cannot read config"):
            load_config(path)

    def test_invalid_transport(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text('transport = "carrier-pigeon"\n', encoding="utf-8")
        with pytest.raises(ConfigError, match="transport"):
            load_config(path)

    def test_invalid_protocol(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text('protocol = "v9"\n', encoding="utf-8")
        with pytest.raises(ConfigError, match="protocol"):
            load_config(path)

    def test_protocol_rendered_and_parsed(self):
        import tomllib

        for protocol in ("auto", "v3", "v4"):
            config = Config(protocol=protocol)
            data = tomllib.loads(render_toml(config))
            assert data["protocol"] == protocol
        assert 'protocol = "auto"' in render_toml(Config())

    def test_invalid_latitude(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text("[site]\nlatitude = 123.0\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="latitude"):
            load_config(path)

    def test_invalid_timezone(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text('[site]\ntimezone = "Mars/Olympus"\n', encoding="utf-8")
        with pytest.raises(ConfigError, match="timezone"):
            load_config(path)

    def test_bad_port(self, tmp_path):
        path = tmp_path / "c.toml"
        path.write_text("port = 0\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="port"):
            load_config(path)


class TestSiteConfig:
    def test_local_time_and_offset(self):
        site = SiteConfig(55.6761, 12.5683, "Europe/Copenhagen")
        winter = datetime(2025, 1, 15, 12, 0, tzinfo=UTC)
        summer = datetime(2025, 7, 15, 12, 0, tzinfo=UTC)
        assert site.utc_offset(winter) == timedelta(hours=1)
        assert site.utc_offset(summer) == timedelta(hours=2)
        assert site.local_time(winter).hour == 13
        assert site.local_time(summer).hour == 14

    def test_naive_now_assumed_utc(self):
        site = SiteConfig(0.0, 0.0, "UTC")
        assert site.local_time(datetime(2025, 1, 1, 0, 0)).utcoffset() == timedelta(0)

    def test_render_toml_is_parseable(self):
        config = Config(site=SiteConfig(1.5, -2.25, "Europe/Berlin"))
        import tomllib

        data = tomllib.loads(render_toml(config))
        assert data["host"] == config.host
        assert data["site"]["timezone"] == "Europe/Berlin"
