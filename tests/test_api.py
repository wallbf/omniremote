import asyncio
import json
import socket

import aiohttp
import pytest

from omniremote.api.server import ApiServer
from omniremote.config import config_from_mapping
from omniremote.drivers.base import DeviceDriver, DriverCapabilities, ProbeResult
from omniremote.keys import STANDARD_KEYS
from omniremote.manager import DeviceManager


class ApiDriver(DeviceDriver):
    driver_name = "fake"

    def __init__(self, device, online=False):
        super().__init__(device.id, device.name)
        self.online = online
        self.probes = 0
        self.power_calls = []
        self.key_calls = []
        self.power_gate = None

    def capabilities(self):
        return DriverCapabilities(tuple(STANDARD_KEYS) + ("wakeup", "sleep"))

    async def probe(self):
        self.probes += 1
        return ProbeResult(self.online, "" if self.online is not None else "unknown")

    async def power_on(self):
        self.power_calls.append("on")
        if self.power_gate:
            await self.power_gate.wait()
        self.online = True

    async def power_off(self):
        self.power_calls.append("off")
        if self.power_gate:
            await self.power_gate.wait()
        self.online = False

    async def send_key(self, key, hold_ms):
        self.key_calls.append((key, hold_ms))


def make_config(*, devices=("tv",), ble_enabled=False):
    return config_from_mapping(
        {
            "api": {"unix_socket": None, "http_listen": ""},
            "ble": {"enabled": ble_enabled},
            "devices": [
                {
                    "id": device_id,
                    "name": device_id.upper(),
                    "driver": "fake",
                    "ble": None,
                    "lan": None,
                }
                for device_id in devices
            ],
        }
    )


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def start_api(config, drivers, ble=None):
    manager = DeviceManager(
        config, ble=ble, driver_factory=lambda device, _ble: drivers[device.id]
    )
    await manager.start()
    port = free_port()
    server = ApiServer(manager, unix_socket=None, http_listen=f"127.0.0.1:{port}")
    await server.start()
    return manager, server, f"http://127.0.0.1:{port}"


@pytest.fixture
async def api():
    config = make_config()
    driver = ApiDriver(config.devices[0], online=False)
    manager, server, base = await start_api(config, {"tv": driver})
    async with aiohttp.ClientSession() as session:
        yield session, base, manager, driver
    await server.stop()
    await manager.stop()


async def request(session, method, base, path, body=None, raw=None):
    kwargs = {}
    if raw is not None:
        kwargs["data"] = raw
    elif body is not None:
        kwargs["json"] = body
    async with session.request(method, base + path, **kwargs) as response:
        return response.status, await response.json(content_type=None)


async def test_health(api):
    session, base, manager, _ = api
    status, payload = await request(session, "GET", base, "/v1/health")
    assert status == 200
    assert payload["ok"] is True
    assert payload["version"] == "0.1.0"
    assert payload["devices"] == 1
    assert payload["ble"] is None


async def test_devices_metadata_and_supported_keys(api):
    session, base, _, _ = api
    status, payload = await request(session, "GET", base, "/v1/devices")
    assert status == 200
    device = payload["devices"][0]
    assert device["id"] == "tv"
    assert device["driver"] == "fake"
    assert device["online"] is False
    assert "power" in device["supported_keys"]
    assert "volume_up" in device["supported_keys"]
    assert device["capabilities"]["power"] == {
        "on": True, "off": True, "exact_probe": False
    }


async def test_single_device_and_unknown_device(api):
    session, base, _, _ = api
    status, payload = await request(session, "GET", base, "/v1/devices/tv")
    assert status == 200 and payload["device"]["id"] == "tv"
    status, payload = await request(session, "GET", base, "/v1/devices/missing")
    assert status == 404
    assert payload == {
        "ok": False,
        "error": {"code": "unknown_device", "message": "Unknown device: missing"},
    }


async def test_power_on_and_off(api):
    session, base, _, driver = api
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": "on"}
    )
    assert status == 200 and payload["device"]["online"] is True
    assert driver.power_calls == ["on"]
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": "off"}
    )
    assert status == 200 and payload["device"]["online"] is False
    assert driver.power_calls == ["on", "off"]


async def test_power_same_target_is_noop(api):
    session, base, _, driver = api
    driver.online = True
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": "on"}
    )
    assert status == 200 and payload["device"]["online"] is True
    assert driver.power_calls == []


async def test_power_validation_errors(api):
    session, base, _, _ = api
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": "toggle"}
    )
    assert status == 400
    assert payload["error"]["code"] == "invalid_request"
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", raw="{broken"
    )
    assert status == 400
    assert payload["error"]["code"] == "invalid_request"
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": True}
    )
    assert status == 400


async def test_power_unknown_state(api):
    session, base, _, driver = api
    driver.online = None
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": "on"}
    )
    assert status == 409
    assert payload["error"]["code"] == "unknown_power_state"


async def test_power_busy_conflict(api):
    session, base, _, driver = api
    driver.power_gate = asyncio.Event()
    first = asyncio.create_task(
        request(session, "POST", base, "/v1/devices/tv/power", {"target": "on"})
    )
    while not driver.power_calls:
        await asyncio.sleep(0)
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/power", {"target": "off"}
    )
    assert status == 409
    assert payload["error"]["code"] == "power_busy"
    driver.power_gate.set()
    status, payload = await first
    assert status == 200


async def test_keys_aliases_repeat_and_delay(api):
    session, base, _, driver = api
    driver.online = True
    status, payload = await request(
        session,
        "POST",
        base,
        "/v1/devices/tv/keys",
        {
            "keys": ["volup", "playpause"],
            "hold_ms": 100,
            "repeats": 2,
            "delay_ms": 0,
        },
    )
    assert status == 200
    assert payload["sent"] == ["volume_up", "play_pause", "volume_up", "play_pause"]
    assert driver.key_calls == [("volume_up", 100), ("play_pause", 100)] * 2


async def test_keys_reject_power_unknown_and_standby(api):
    session, base, _, driver = api
    driver.online = True
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/keys", {"keys": ["power"]}
    )
    assert status == 409 and payload["error"]["code"] == "use_power_endpoint"
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/keys", {"keys": ["nope"]}
    )
    assert status == 422 and payload["error"]["code"] == "unknown_key"
    driver.online = False
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/keys", {"keys": ["up"]}
    )
    assert status == 409 and payload["error"]["code"] == "device_in_standby"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"keys": []},
        {"keys": ["up"], "hold_ms": 79},
        {"keys": ["up"], "repeats": 0},
        {"keys": ["up"], "delay_ms": -1},
        {"keys": ["up"] * 21},
    ],
)
async def test_keys_validation(api, body):
    session, base, _, _ = api
    status, payload = await request(
        session, "POST", base, "/v1/devices/tv/keys", body
    )
    assert status == 400
    assert payload["ok"] is False


async def test_unknown_route_and_method_return_json(api):
    session, base, _, _ = api
    status, payload = await request(session, "GET", base, "/v1/unknown")
    assert status == 404
    assert payload["ok"] is False
    status, payload = await request(session, "GET", base, "/v1/devices/tv/power")
    assert status == 405
    assert payload["ok"] is False


async def test_pairing_window_requires_ble():
    config = make_config(devices=())
    manager = DeviceManager(config, ble=None, driver_factory=lambda d, b: None)
    await manager.start()
    port = free_port()
    server = ApiServer(manager, unix_socket=None, http_listen=f"127.0.0.1:{port}")
    await server.start()
    try:
        async with aiohttp.ClientSession() as session:
            status, payload = await request(
                session, "POST", f"http://127.0.0.1:{port}",
                "/v1/ble/pairing-window", {"seconds": 60}
            )
        assert status == 400
        assert payload["error"]["code"] == "pairing_window_unsupported"
    finally:
        await server.stop()
        await manager.stop()


async def test_pairing_window_with_ble():
    class FakeBle:
        def health(self):
            return {"ok": True, "connected": False}

        def open_pairing_window(self, seconds):
            return {"pairing_open": seconds > 0, "pair_window_remaining": seconds}

        async def stop(self):
            pass

    config = make_config(devices=())
    manager = DeviceManager(config, ble=FakeBle(), driver_factory=lambda d, b: None)
    await manager.start()
    port = free_port()
    server = ApiServer(manager, unix_socket=None, http_listen=f"127.0.0.1:{port}")
    await server.start()
    try:
        async with aiohttp.ClientSession() as session:
            status, payload = await request(
                session, "POST", f"http://127.0.0.1:{port}",
                "/v1/ble/pairing-window", {"seconds": 60}
            )
            assert status == 200
            assert payload["pairing_open"] is True
            status, payload = await request(
                session, "POST", f"http://127.0.0.1:{port}",
                "/v1/ble/pairing-window", {"seconds": 3601}
            )
            assert status == 400
    finally:
        await server.stop()
        await manager.stop()


async def test_unix_socket_endpoint(tmp_path):
    config = make_config(devices=())
    manager = DeviceManager(config, ble=None, driver_factory=lambda d, b: None)
    await manager.start()
    path = tmp_path / "control.sock"
    server = ApiServer(manager, unix_socket=str(path), http_listen=None)
    try:
        await server.start()
    except (OSError, NotImplementedError) as error:
        await manager.stop()
        pytest.skip(f"Unix sockets are unavailable: {error}")
    try:
        connector = aiohttp.UnixConnector(path=str(path))
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get("http://localhost/v1/health") as response:
                payload = await response.json(content_type=None)
        assert payload["ok"] is True
    finally:
        await server.stop()
        await manager.stop()
    assert not path.exists()
