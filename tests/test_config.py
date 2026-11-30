import json
from pathlib import Path

import pytest
import yaml

from omniremote.config import (
    config_from_mapping,
    load_config,
    parse_listen,
    to_mapping,
)
from omniremote.errors import ConfigError


def minimal():
    return {
        "api": {"unix_socket": "/tmp/omni.sock", "http_listen": ""},
        "ble": {"state_dir": "/tmp/ble"},
        "devices": [
            {
                "id": "tv",
                "name": "Living Room",
                "driver": "xiaomi_tv",
                "ble": {"peer_address": "aa:bb:cc:dd:ee:ff"},
                "lan": {"host": "10.0.0.5", "port": 6095},
            }
        ],
    }


def test_minimal_config_and_serialization():
    config = config_from_mapping(minimal())
    assert config.api.unix_socket == "/tmp/omni.sock"
    assert config.api.http_listen is None
    assert config.ble.device_name == "OmniRemote"
    assert config.ble.enabled is True
    assert config.devices[0].ble.peer_address == "AA:BB:CC:DD:EE:FF"
    assert config.ble_peers == ("AA:BB:CC:DD:EE:FF",)
    serialized = to_mapping(config)
    assert serialized["devices"][0]["lan"]["port"] == 6095
    assert config.device("tv").name == "Living Room"


def test_load_yaml_and_json(tmp_path):
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(yaml.safe_dump(minimal()), encoding="utf-8")
    assert load_config(yaml_path).devices[0].id == "tv"
    json_path = tmp_path / "config.json"
    json_path.write_text(json.dumps(minimal()), encoding="utf-8")
    assert load_config(json_path).devices[0].id == "tv"


@pytest.mark.parametrize(
    "listen",
    ["127.0.0.1:8787", "0.0.0.0:80", "[::1]:8787"],
)
def test_parse_listen(listen):
    assert parse_listen(listen)[1] > 0


@pytest.mark.parametrize(
    "value",
    ["", "no-port", "host:0", "host:70000", "[::1]8787", "host:abc"],
)
def test_parse_listen_rejects(value):
    with pytest.raises(ConfigError):
        parse_listen(value)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda c: c["devices"].append(dict(c["devices"][0])), "unique"),
        (lambda c: c["devices"][0].update(id="Bad ID"), "id"),
        (lambda c: c["devices"][0]["ble"].update(peer_address="nope"), "address"),
        (lambda c: c["devices"][0]["lan"].update(port=0), "port"),
        (lambda c: c["ble"].update(device_name=""), "device_name"),
        (lambda c: c["ble"].update(device_name="x" * 19), "18"),
        (lambda c: c["ble"].update(adapter="ttyUSB0"), "hci0"),
        (lambda c: c["devices"][0].update(ble=None, lan=None), "ble"),
    ],
)
def test_invalid_configs_are_rejected(mutate, message):
    data = minimal()
    try:
        mutate(data)
    except Exception:
        pass
    with pytest.raises(ConfigError) as error:
        # The last case is valid at the config layer and rejected by the driver.
        config = config_from_mapping(data)
        from omniremote.drivers.registry import create_driver

        create_driver(config.devices[0])
    assert message.lower() in str(error.value).lower()


def test_duplicate_peers_rejected():
    data = minimal()
    second = dict(data["devices"][0])
    second["id"] = "tv2"
    data["devices"].append(second)
    with pytest.raises(ConfigError, match="peer"):
        config_from_mapping(data)


def test_missing_required_device_fields():
    for field in ("id", "name", "driver"):
        data = minimal()
        data["devices"][0].pop(field)
        with pytest.raises(ConfigError):
            config_from_mapping(data)


def test_unknown_top_level_and_empty_devices_allowed():
    data = minimal()
    data["future_field"] = {"x": 1}
    data["devices"] = []
    assert config_from_mapping(data).devices == ()


def test_invalid_yaml(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("devices: [", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML"):
        load_config(path)


def test_unreadable_config(tmp_path):
    with pytest.raises(ConfigError, match="Cannot read"):
        load_config(tmp_path / "missing.yaml")
