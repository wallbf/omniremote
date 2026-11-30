import pytest

from omniremote.config import BleDeviceConfig, DeviceConfig, LanConfig
from omniremote.drivers.xiaomi_tv import XiaomiTvDriver
from omniremote.errors import ConfigError, TransportUnavailable
from omniremote.transports.lan.http_client import LanRefused, LanUnavailable


class FakeLan:
    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.urls = []
        self.closed = False

    async def get_json(self, url):
        self.urls.append(url)
        if self.error:
            raise self.error
        return self.reply

    async def close(self):
        self.closed = True


class FakeBle:
    def __init__(self, health=None, error=None):
        self.health_value = health or {
            "connected": True,
            "encrypted": True,
            "authorized_peer": True,
        }
        self.error = error
        self.presses = []
        self.closed = False

    def health(self):
        return self.health_value

    async def press(self, key, hold_ms, *, expected_peer):
        self.presses.append((key, hold_ms, expected_peer))
        if self.error:
            raise self.error

    async def close(self):
        self.closed = True


def device(lan=True, peer="AA:BB:CC:DD:EE:FF"):
    return DeviceConfig(
        id="tv",
        name="TV",
        driver="xiaomi_tv",
        ble=BleDeviceConfig(peer) if peer else None,
        lan=LanConfig("10.0.0.5", 6095) if lan else None,
    )


def test_requires_ble_peer():
    with pytest.raises(ConfigError):
        XiaomiTvDriver(device(peer=None), FakeBle())


async def test_probe_online_and_exact_url():
    lan = FakeLan(reply={"status": 0})
    driver = XiaomiTvDriver(device(), FakeBle(), http=lan)
    result = await driver.probe()
    assert result.online is True
    assert result.transport_ready is True
    assert lan.urls == ["http://10.0.0.5:6095/request?action=isalive"]


async def test_probe_refused_becomes_confirmed_standby_only_with_encrypted_ble():
    driver = XiaomiTvDriver(device(), FakeBle(), http=FakeLan(error=LanRefused("no")))
    result = await driver.probe()
    assert result.online is False

    unhealthy = FakeBle(health={"connected": True, "encrypted": False})
    driver = XiaomiTvDriver(device(), unhealthy, http=FakeLan(error=LanRefused("no")))
    result = await driver.probe()
    assert result.online is None


async def test_probe_timeout_is_unknown_not_standby():
    driver = XiaomiTvDriver(device(), FakeBle(), http=FakeLan(error=LanUnavailable("timeout")))
    result = await driver.probe()
    assert result.online is None
    assert "timeout" in result.reason


async def test_probe_without_lan_is_unknown():
    driver = XiaomiTvDriver(device(lan=False), FakeBle())
    result = await driver.probe()
    assert result.online is None
    assert result.transport_ready is True


async def test_power_on_uses_ble_power_with_expected_peer():
    ble = FakeBle()
    driver = XiaomiTvDriver(device(), ble, http=FakeLan(reply={"status": 0}))
    await driver.power_on()
    assert ble.presses == [("power", 80, "AA:BB:CC:DD:EE:FF")]


async def test_power_off_uses_lan_keyevent():
    lan = FakeLan(reply={"status": 0})
    driver = XiaomiTvDriver(device(), FakeBle(), http=lan)
    await driver.power_off()
    assert lan.urls == [
        "http://10.0.0.5:6095/controller?action=keyevent&keycode=power"
    ]


async def test_power_off_rejected_response_and_ble_fallback():
    driver = XiaomiTvDriver(device(), FakeBle(), http=FakeLan(reply={"status": 1}))
    with pytest.raises(TransportUnavailable):
        await driver.power_off()

    ble = FakeBle()
    driver = XiaomiTvDriver(device(lan=False), ble)
    await driver.power_off()
    assert ble.presses == [("power", 80, "AA:BB:CC:DD:EE:FF")]


async def test_send_key_normalizes_and_passes_hold():
    ble = FakeBle()
    driver = XiaomiTvDriver(device(), ble, http=FakeLan(reply={"status": 0}))
    await driver.send_key("volup", 120)
    assert ble.presses == [("volume_up", 120, "AA:BB:CC:DD:EE:FF")]


async def test_capabilities_declare_power_and_exact_probe():
    driver = XiaomiTvDriver(device(), FakeBle(), http=FakeLan(reply={"status": 0}))
    caps = driver.capabilities()
    assert caps.exact_probe is True
    assert "power" in caps.supported_keys
    assert "wakeup" in caps.supported_keys
    driver = XiaomiTvDriver(device(lan=False), FakeBle())
    assert driver.capabilities().exact_probe is False


async def test_ble_press_failure_propagates_for_state_machine():
    driver = XiaomiTvDriver(device(), FakeBle(error=RuntimeError("not connected")),
                            http=FakeLan(reply={"status": 0}))
    with pytest.raises(RuntimeError):
        await driver.power_on()


async def test_close_closes_lan_client():
    lan = FakeLan(reply={"status": 0})
    driver = XiaomiTvDriver(device(), FakeBle(), http=lan)
    await driver.close()
    assert lan.closed is True
