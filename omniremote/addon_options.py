"""Translate Home Assistant add-on options.json into the core YAML config."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping

from .config import config_from_mapping, to_mapping
from .errors import ConfigError


def options_to_mapping(options: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(options, Mapping):
        raise ConfigError("Add-on options must be an object")
    devices = options.get("devices", [])
    if not isinstance(devices, list):
        raise ConfigError("options.devices must be a list")
    mapped_devices: list[dict[str, Any]] = []
    for index, value in enumerate(devices):
        if not isinstance(value, Mapping):
            raise ConfigError(f"options.devices[{index}] must be an object")
        entry: dict[str, Any] = {
            "id": value.get("id"),
            "name": value.get("name"),
            "driver": value.get("driver", "xiaomi_tv"),
            "ble": None,
            "lan": None,
        }
        if value.get("ble_peer"):
            entry["ble"] = {"peer_address": value["ble_peer"]}
        if value.get("lan_host"):
            entry["lan"] = {
                "host": value["lan_host"],
                "port": value.get("lan_port", 6095),
            }
        mapped_devices.append(entry)
    return {
        "api": {
            "unix_socket": options.get("unix_socket", "/share/omniremote/control.sock"),
            "http_listen": options.get("http_listen", "127.0.0.1:8787"),
        },
        "ble": {
            "enabled": options.get("ble_enabled", True),
            "adapter": options.get("adapter", "hci0"),
            "device_name": options.get("device_name", "OmniRemote"),
            "legacy_chip_compat": options.get("legacy_chip_compat", True),
            "state_dir": options.get("state_dir", "/data/ble"),
            "pair_window": options.get("pair_window", 0),
        },
        "devices": mapped_devices,
    }


def write_options(options_path: str | Path, output_path: str | Path) -> dict[str, Any]:
    source = Path(options_path)
    try:
        options = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigError(f"Cannot read add-on options: {type(error).__name__}") from None
    config = config_from_mapping(options_to_mapping(options))
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    import yaml

    temp = destination.with_name(destination.name + ".tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        try:
            os.fchmod(stream.fileno(), 0o600)
        except (AttributeError, NotImplementedError, OSError):
            if os.name == "posix":
                raise
        yaml.safe_dump(to_mapping(config), stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, destination)
    return {"ok": True, "config": str(destination), "devices": len(config.devices)}


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2:
        print("usage: python -m omniremote.addon_options OPTIONS.json OUTPUT.yaml",
              file=sys.stderr)
        return 2
    try:
        result = write_options(arguments[0], arguments[1])
    except ConfigError as error:
        print(json.dumps({"ok": False, "error": error.as_dict()}, indent=2))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
