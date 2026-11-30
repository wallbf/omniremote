import json
import os
from pathlib import Path
import stat

import pytest
import yaml

from omniremote.addon_options import main, options_to_mapping, write_options
from omniremote.config import load_config
from omniremote.errors import ConfigError


def options(**overrides):
    value = {
        "device_name": "OmniRemote",
        "adapter": "hci0",
        "http_listen": "127.0.0.1:8787",
        "unix_socket": "/share/omniremote/control.sock",
        "legacy_chip_compat": True,
        "pair_window": 0,
        "devices": [
            {
                "id": "tv",
                "name": "TV",
                "driver": "xiaomi_tv",
                "ble_peer": "AA:BB:CC:DD:EE:FF",
                "lan_host": "10.0.0.50",
                "lan_port": 6095,
            }
        ],
    }
    value.update(overrides)
    return value


def test_options_to_mapping_and_config_roundtrip(tmp_path):
    source = tmp_path / "options.json"
    source.write_text(json.dumps(options()), encoding="utf-8")
    output = tmp_path / "config.yaml"
    result = write_options(source, output)
    assert result["devices"] == 1
    config = load_config(output)
    assert config.api.http_listen == "127.0.0.1:8787"
    assert config.devices[0].ble.peer_address == "AA:BB:CC:DD:EE:FF"
    assert config.devices[0].lan.host == "10.0.0.50"
    assert yaml.safe_load(output.read_text())["devices"][0]["driver"] == "xiaomi_tv"
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_optional_lan_fields():
    mapping = options_to_mapping(options(devices=[
        {"id": "tv", "name": "TV", "driver": "xiaomi_tv", "ble_peer": "AA:BB:CC:DD:EE:FF"}
    ]))
    assert mapping["devices"][0]["lan"] is None


def test_http_listen_defaults_to_loopback():
    mapping = options_to_mapping({"devices": []})
    assert mapping["api"]["http_listen"] == "127.0.0.1:8787"
    assert mapping["api"]["unix_socket"] == "/share/omniremote/control.sock"


def test_invalid_options_are_rejected(tmp_path):
    from omniremote.config import config_from_mapping

    with pytest.raises(ConfigError):
        config_from_mapping(options_to_mapping({"devices": [
            {"id": "Bad", "name": "TV", "driver": "xiaomi_tv",
             "ble_peer": "AA:BB:CC:DD:EE:FF"}
        ]}))
    with pytest.raises(ConfigError):
        options_to_mapping({"devices": "nope"})
    source = tmp_path / "options.json"
    source.write_text("{broken", encoding="utf-8")
    with pytest.raises(ConfigError):
        write_options(source, tmp_path / "config.yaml")


def test_cli_main_writes_config(tmp_path, capsys):
    source = tmp_path / "options.json"
    source.write_text(json.dumps(options()), encoding="utf-8")
    output = tmp_path / "config.yaml"
    assert main([str(source), str(output)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert output.exists()
