"""Configuration loading and strict validation.

No addresses, names or credentials from any real installation are embedded
here.  The defaults are deliberately generic and safe for public use.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Mapping

from .errors import ConfigError

DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAC_RE = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")
ADAPTER_RE = re.compile(r"^hci[0-9]+$")


def normalize_mac(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("Bluetooth peer address must be a string")
    candidate = value.strip().upper().removesuffix("/P")
    if not MAC_RE.fullmatch(candidate):
        raise ConfigError("Bluetooth peer address must be colon-separated hexadecimal")
    return candidate


@dataclass(frozen=True)
class LanConfig:
    host: str
    port: int = 6095
    timeout: float = 2.0


@dataclass(frozen=True)
class BleDeviceConfig:
    peer_address: str


@dataclass(frozen=True)
class DeviceConfig:
    id: str
    name: str
    driver: str
    ble: BleDeviceConfig | None = None
    lan: LanConfig | None = None
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ApiConfig:
    unix_socket: str | None = "/share/omniremote/control.sock"
    http_listen: str | None = None

    def parsed_http_listen(self) -> tuple[str, int] | None:
        if not self.http_listen:
            return None
        return parse_listen(self.http_listen)


@dataclass(frozen=True)
class BleConfig:
    enabled: bool = True
    adapter: str = "hci0"
    device_name: str = "OmniRemote"
    legacy_chip_compat: bool = True
    state_dir: Path = Path("/data/ble")
    pair_window: int = 0


@dataclass(frozen=True)
class AppConfig:
    api: ApiConfig = field(default_factory=ApiConfig)
    ble: BleConfig = field(default_factory=BleConfig)
    devices: tuple[DeviceConfig, ...] = ()

    @property
    def ble_peers(self) -> tuple[str, ...]:
        peers = [device.ble.peer_address for device in self.devices if device.ble]
        return tuple(dict.fromkeys(peers))

    def device(self, device_id: str) -> DeviceConfig:
        for device in self.devices:
            if device.id == device_id:
                return device
        raise ConfigError(f"Unknown device id: {device_id}")


def _mapping(value: object, label: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{label} must be a mapping")
    return value


def _optional_str(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a string or null")
    value = value.strip()
    return value or None


def _bool(value: object, label: str, default: bool) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise ConfigError(f"{label} must be a boolean")
    return value


def _int(value: object, label: str, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigError(f"{label} must be an integer from {minimum} to {maximum}")
    return value


def parse_listen(value: str) -> tuple[str, int]:
    """Parse ``host:port`` (IPv6 may use ``[addr]:port``)."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("HTTP listen address must be host:port")
    text = value.strip()
    if text.startswith("["):
        end = text.find("]")
        if end < 0 or not text[end + 1 :].startswith(":"):
            raise ConfigError("Invalid IPv6 listen address")
        host, port_text = text[1:end], text[end + 2 :]
    else:
        if ":" not in text:
            raise ConfigError("HTTP listen address must be host:port")
        host, port_text = text.rsplit(":", 1)
    if not host:
        raise ConfigError("HTTP listen host must not be empty")
    try:
        port = int(port_text)
    except ValueError as error:
        raise ConfigError("HTTP listen port must be numeric") from error
    if not 1 <= port <= 65535:
        raise ConfigError("HTTP listen port must be from 1 to 65535")
    return host, port


def _parse_lan(value: object) -> LanConfig | None:
    if value is None:
        return None
    data = _mapping(value, "devices[].lan")
    host = data.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ConfigError("devices[].lan.host must be a non-empty string")
    port = _int(data.get("port"), "devices[].lan.port", 6095, 1, 65535)
    timeout_value = data.get("timeout", 2.0)
    if type(timeout_value) not in (int, float) or not 0.1 <= float(timeout_value) <= 30:
        raise ConfigError("devices[].lan.timeout must be from 0.1 to 30 seconds")
    return LanConfig(host=host.strip(), port=port, timeout=float(timeout_value))


def _parse_ble_device(value: object) -> BleDeviceConfig | None:
    if value is None:
        return None
    data = _mapping(value, "devices[].ble")
    peer = data.get("peer_address")
    if peer is None:
        raise ConfigError("devices[].ble.peer_address is required")
    return BleDeviceConfig(peer_address=normalize_mac(peer))


def _parse_device(value: object, index: int) -> DeviceConfig:
    data = _mapping(value, f"devices[{index}]")
    device_id = data.get("id")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
        raise ConfigError(
            f"devices[{index}].id must match {DEVICE_ID_RE.pattern}"
        )
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"devices[{index}].name must be a non-empty string")
    driver = data.get("driver")
    if not isinstance(driver, str) or not driver.strip():
        raise ConfigError(f"devices[{index}].driver must be a non-empty string")
    options = _mapping(data.get("options"), f"devices[{index}].options")
    return DeviceConfig(
        id=device_id,
        name=name.strip(),
        driver=driver.strip(),
        ble=_parse_ble_device(data.get("ble")),
        lan=_parse_lan(data.get("lan")),
        options=dict(options),
    )


def config_from_mapping(raw: object) -> AppConfig:
    data = _mapping(raw, "config")

    api_data = _mapping(data.get("api"), "api")
    unix_socket = _optional_str(api_data.get("unix_socket", "/share/omniremote/control.sock"),
                                "api.unix_socket")
    http_listen = _optional_str(api_data.get("http_listen", ""), "api.http_listen")
    if http_listen is not None:
        parse_listen(http_listen)  # fail early with a precise message

    ble_data = _mapping(data.get("ble"), "ble")
    name = ble_data.get("device_name", "OmniRemote")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("ble.device_name must be a non-empty string")
    name = name.strip()
    if len(name.encode("utf-8")) > 18:
        raise ConfigError("ble.device_name must be at most 18 UTF-8 bytes so the advertisement fits")
    adapter = ble_data.get("adapter", "hci0")
    if not isinstance(adapter, str) or not ADAPTER_RE.fullmatch(adapter):
        raise ConfigError("ble.adapter must look like hci0")
    state_dir = ble_data.get("state_dir", "/data/ble")
    if not isinstance(state_dir, (str, Path)) or not str(state_dir).strip():
        raise ConfigError("ble.state_dir must be a non-empty path")
    ble = BleConfig(
        enabled=_bool(ble_data.get("enabled"), "ble.enabled", True),
        adapter=adapter,
        device_name=name,
        legacy_chip_compat=_bool(ble_data.get("legacy_chip_compat"),
                                 "ble.legacy_chip_compat", True),
        state_dir=Path(state_dir),
        pair_window=_int(ble_data.get("pair_window"), "ble.pair_window", 0, 0, 3600),
    )

    devices_value = data.get("devices", [])
    if not isinstance(devices_value, list):
        raise ConfigError("devices must be a list")
    devices = tuple(_parse_device(entry, index) for index, entry in enumerate(devices_value))
    ids = [device.id for device in devices]
    if len(ids) != len(set(ids)):
        raise ConfigError("Device ids must be unique")
    peers = [device.ble.peer_address for device in devices if device.ble]
    if len(peers) != len(set(peers)):
        raise ConfigError("Each Bluetooth peer address may belong to only one device")
    return AppConfig(api=ApiConfig(unix_socket=unix_socket, http_listen=http_listen),
                     ble=ble, devices=devices)


def load_config(path: str | Path) -> AppConfig:
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"Cannot read config {source}: {error.strerror}") from error
    if source.suffix.lower() in (".json",):
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            raise ConfigError(f"Invalid JSON config: {error.msg}") from None
    else:
        try:
            import yaml
        except ImportError as error:  # pragma: no cover - dependency is declared
            raise ConfigError("PyYAML is required to read YAML configuration") from error
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as error:
            raise ConfigError(f"Invalid YAML config: {error}") from None
    return config_from_mapping(raw)


def to_mapping(config: AppConfig) -> dict[str, Any]:
    """Serialize config for diagnostics/tests (never contains secrets)."""
    return {
        "api": {
            "unix_socket": config.api.unix_socket,
            "http_listen": config.api.http_listen,
        },
        "ble": {
            "enabled": config.ble.enabled,
            "adapter": config.ble.adapter,
            "device_name": config.ble.device_name,
            "legacy_chip_compat": config.ble.legacy_chip_compat,
            "state_dir": str(config.ble.state_dir),
            "pair_window": config.ble.pair_window,
        },
        "devices": [
            {
                "id": device.id,
                "name": device.name,
                "driver": device.driver,
                "ble": {"peer_address": device.ble.peer_address} if device.ble else None,
                "lan": (
                    {
                        "host": device.lan.host,
                        "port": device.lan.port,
                        "timeout": device.lan.timeout,
                    }
                    if device.lan
                    else None
                ),
            }
            for device in config.devices
        ],
    }
