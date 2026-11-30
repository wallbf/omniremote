import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from omniremote import cli
from omniremote.api.server import ApiServer
from omniremote.config import config_from_mapping
from omniremote.drivers.base import DeviceDriver, DriverCapabilities, ProbeResult
from omniremote.keys import STANDARD_KEYS
from omniremote.manager import DeviceManager

ROOT = Path(__file__).resolve().parent.parent


class CliDriver(DeviceDriver):
    driver_name = "fake"

    def __init__(self, device):
        super().__init__(device.id, device.name)
        self.online = True
        self.power_calls = []
        self.key_calls = []

    def capabilities(self):
        return DriverCapabilities(tuple(STANDARD_KEYS) + ("wakeup", "sleep"))

    async def probe(self):
        return ProbeResult(self.online)

    async def power_on(self):
        self.power_calls.append("on")
        self.online = True

    async def power_off(self):
        self.power_calls.append("off")
        self.online = False

    async def send_key(self, key, hold_ms):
        self.key_calls.append((key, hold_ms))


def test_migrate_cli_outputs_no_secret(tmp_path, capsys):
    source = tmp_path / "old"
    source.mkdir()
    (source / "bumble-keys.json").write_text('{"C1:22:33:44:55:66": {}}', encoding="utf-8")
    (source / "static-addr").write_text("C1:22:33:44:55:66\n", encoding="utf-8")
    code = cli.main([
        "migrate-legacy", "--source", str(source), "--target", str(tmp_path / "new")
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    assert all("content" not in item for item in payload["files"])
    assert payload["files"][0]["bytes"] > 0
    assert (tmp_path / "new" / "ble" / "bumble-keys.json").exists()


def test_migrate_cli_failure_is_json(tmp_path, capsys):
    code = cli.main([
        "migrate-legacy", "--source", str(tmp_path / "missing"),
        "--target", str(tmp_path / "new"),
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_config"


async def test_cli_devices_power_and_press_over_tcp():
    config = config_from_mapping({
        "api": {"unix_socket": None, "http_listen": ""},
        "ble": {"enabled": False},
        "devices": [{"id": "tv", "name": "TV", "driver": "fake"}],
    })
    driver = CliDriver(config.devices[0])
    manager = DeviceManager(config, ble=None, driver_factory=lambda device, ble: driver)
    await manager.start()
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = ApiServer(manager, unix_socket=None, http_listen=f"127.0.0.1:{port}")
    await server.start()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)

    async def run(*arguments):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "omniremote", *arguments,
            cwd=ROOT, env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate()
        return process.returncode, out.decode(), err.decode()

    try:
        code, out, err = await run("devices", "--url", f"http://127.0.0.1:{port}")
        assert code == 0, err
        assert json.loads(out)["devices"][0]["id"] == "tv"

        code, out, err = await run(
            "power", "tv", "off", "--url", f"http://127.0.0.1:{port}"
        )
        assert code == 0, err
        assert json.loads(out)["device"]["online"] is False
        assert driver.power_calls == ["off"]

        code, out, err = await run(
            "press", "tv", "volup", "--url", f"http://127.0.0.1:{port}"
        )
        assert code != 0  # offline after power off
        assert json.loads(out)["error"]["code"] == "device_in_standby"

        driver.online = True
        code, out, err = await run(
            "press", "tv", "volup", "--url", f"http://127.0.0.1:{port}"
        )
        assert code == 0, err
        assert json.loads(out)["sent"] == ["volume_up"]
    finally:
        await server.stop()
        await manager.stop()
