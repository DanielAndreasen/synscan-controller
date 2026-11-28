"""Configuration for synscan-controller.

Lives at ``~/.config/synscan-controller/config.toml`` (honours
``$XDG_CONFIG_HOME``; override the file with ``--config PATH`` or the
``SYNSCAN_CONTROLLER_CONFIG`` environment variable)::

    host = "192.168.4.1"     # SynScan WiFi adapter AP address
    port = 4030              # TCP (primary)
    udp_port = 11880         # UDP (fallback)
    transport = "auto"       # "tcp" | "udp" | "auto" (tcp first, udp fallback)
    protocol = "auto"        # "auto" | "v3" | "v4" SynScan dialect (auto = detect via :V#)
    timeout = 5.0            # seconds to wait for a '#'-terminated reply

    [site]
    latitude = 55.6761
    longitude = 12.5683
    timezone = "Europe/Copenhagen"
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_DIR = "synscan-controller"
CONFIG_FILENAME = "config.toml"
ENV_CONFIG_PATH = "SYNSCAN_CONTROLLER_CONFIG"

#: Default SSID/AP address of the SynScan WiFi adapter.
DEFAULT_HOST = "192.168.4.1"
#: TCP port of the WiFi adapter in AP mode (primary transport).
TCP_PORT = 4030
#: TCP port of the WiFi adapter in station (LAN) mode — the adapter's
#: "SynScan Communication Protocol" port; AP mode uses :4030 instead.
TCP_PORT_LAN = 11882
#: UDP port of the WiFi adapter (fallback transport).
UDP_PORT = 11880
#: Default reply timeout; the protocol notes say up to 5 s worst case.
DEFAULT_TIMEOUT = 5.0

TRANSPORTS = ("tcp", "udp", "auto")

#: Protocol dialect settings: "auto" detects at connect, "v3"/"v4" force one.
PROTOCOLS = ("auto", "v3", "v4")


class ConfigError(Exception):
    """The configuration file is missing fields or has invalid values."""


@dataclass(frozen=True)
class SiteConfig:
    """Observing site: coordinates plus IANA timezone."""

    latitude: float
    longitude: float
    timezone: str = "UTC"

    def __post_init__(self) -> None:
        if not -90 <= self.latitude <= 90:
            raise ConfigError(f"latitude out of range [-90, 90]: {self.latitude}")
        if not -180 <= self.longitude <= 180:
            raise ConfigError(f"longitude out of range [-180, 180]: {self.longitude}")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ConfigError(f"unknown timezone: {self.timezone!r}") from e

    def local_time(self, now: datetime) -> datetime:
        """Convert ``now`` to local time at the site."""
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now.astimezone(ZoneInfo(self.timezone))

    def utc_offset(self, now: datetime) -> timedelta:
        """UTC offset of the site timezone at ``now`` (DST-aware)."""
        return self.local_time(now).utcoffset() or timedelta(0)


@dataclass(frozen=True)
class Config:
    """Connection + site configuration."""

    host: str = DEFAULT_HOST
    port: int = TCP_PORT
    udp_port: int = UDP_PORT
    transport: str = "auto"
    protocol: str = "auto"
    timeout: float = DEFAULT_TIMEOUT
    site: SiteConfig = field(
        default_factory=lambda: SiteConfig(55.6761, 12.5683, "Europe/Copenhagen")
    )


def default_config_path() -> Path:
    """``$XDG_CONFIG_HOME/synscan-controller/config.toml`` or ``~/.config/...``."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / APP_DIR / CONFIG_FILENAME


def resolve_config_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    env = os.environ.get(ENV_CONFIG_PATH)
    if env:
        return Path(env).expanduser()
    return default_config_path()


def load_config(path: str | Path | None = None) -> Config:
    """Load the config; create a default file first if none exists."""
    resolved = resolve_config_path(path)
    if not resolved.exists():
        config = Config()
        save_config(config, resolved)
        return config
    try:
        raw = resolved.read_text(encoding="utf-8")
        data = tomllib.loads(raw)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read config {resolved}: {e}") from e
    return _from_toml(data, resolved)


def save_config(config: Config, path: str | Path | None = None) -> Path:
    resolved = resolve_config_path(path) if path is not None else default_config_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(render_toml(config), encoding="utf-8")
    return resolved


def render_toml(config: Config) -> str:
    """Serialize a config to TOML (no third-party writer needed)."""

    def q(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    return (
        "# synscan-controller configuration\n"
        f"host = {q(config.host)}\n"
        f"port = {config.port}\n"
        f"udp_port = {config.udp_port}\n"
        f"transport = {q(config.transport)}\n"
        f"protocol = {q(config.protocol)}\n"
        f"timeout = {config.timeout}\n"
        "\n[site]\n"
        f"latitude = {config.site.latitude}\n"
        f"longitude = {config.site.longitude}\n"
        f"timezone = {q(config.site.timezone)}\n"
    )


def _from_toml(data: dict[str, Any], path: Path) -> Config:
    try:
        site_raw = data.get("site", {})
        if not isinstance(site_raw, dict):
            raise ConfigError("[site] must be a table")
        site = SiteConfig(
            latitude=float(site_raw.get("latitude", 0.0)),
            longitude=float(site_raw.get("longitude", 0.0)),
            timezone=str(site_raw.get("timezone", "UTC")),
        )
        transport = str(data.get("transport", "auto"))
        if transport not in TRANSPORTS:
            raise ConfigError(
                f"transport must be one of {TRANSPORTS}, got {transport!r}"
            )
        protocol = str(data.get("protocol", "auto"))
        if protocol not in PROTOCOLS:
            raise ConfigError(f"protocol must be one of {PROTOCOLS}, got {protocol!r}")
        timeout = float(data.get("timeout", DEFAULT_TIMEOUT))
        if timeout <= 0:
            raise ConfigError(f"timeout must be > 0, got {timeout}")
        port = int(data.get("port", TCP_PORT))
        udp_port = int(data.get("udp_port", UDP_PORT))
        for name, value in (("port", port), ("udp_port", udp_port)):
            if not 1 <= value <= 65535:
                raise ConfigError(f"{name} out of range: {value}")
        host = str(data.get("host", DEFAULT_HOST))
        if not host:
            raise ConfigError("host must not be empty")
        return Config(
            host=host,
            port=port,
            udp_port=udp_port,
            transport=transport,
            protocol=protocol,
            timeout=timeout,
            site=site,
        )
    except ConfigError:
        raise
    except (TypeError, ValueError) as e:
        raise ConfigError(f"invalid config {path}: {e}") from e
