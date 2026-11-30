import asyncio

import pytest

from omniremote.drivers.base import DeviceDriver, DriverCapabilities, ProbeResult
from omniremote.errors import (
    PowerBusy,
    PowerEndpointRequired,
    PowerTransitionFailed,
    StandbyRejected,
    UnknownKey,
    UnknownPowerState,
)
from omniremote.keys import STANDARD_KEYS
from omniremote.state_machine import DeviceController, DeviceState


class FakeDriver(DeviceDriver):
    driver_name = "fake"

    def __init__(self, online=False, keys=None):
        super().__init__("tv", "TV")
        self.online = online
        self.keys = tuple(keys or (set(STANDARD_KEYS) | {"wakeup", "sleep"}))
        self.probe_calls = 0
        self.power_calls = []
        self.key_calls = []
        self.probe_gate = None
        self.power_gate = None
        self.fail_power = None
        self.no_effect = False

    def capabilities(self):
        return DriverCapabilities(self.keys)

    async def probe(self):
        self.probe_calls += 1
        if self.probe_gate is not None:
            await self.probe_gate.wait()
        return ProbeResult(
            self.online,
            "" if self.online is not None else "offline probe unavailable",
            transport_ready=True,
            ble_connected=True,
            ble_encrypted=True,
            ble_authorized=True,
        )

    async def power_on(self):
        self.power_calls.append("on")
        if not self.no_effect:
            self.online = True
        if self.fail_power:
            raise RuntimeError(self.fail_power)
        if self.power_gate is not None:
            await self.power_gate.wait()

    async def power_off(self):
        self.power_calls.append("off")
        if not self.no_effect:
            self.online = False
        if self.fail_power:
            raise RuntimeError(self.fail_power)
        if self.power_gate is not None:
            await self.power_gate.wait()

    async def send_key(self, key, hold_ms):
        self.key_calls.append((key, hold_ms))


def controller(driver, **kwargs):
    return DeviceController(driver, poll_interval=0.01, **kwargs)


async def test_power_on_and_off_confirm_state():
    driver = FakeDriver(online=False)
    ctl = controller(driver)
    state = await ctl.power(True)
    assert state.online is True
    assert driver.power_calls == ["on"]
    assert ctl.power_busy is False
    state = await ctl.power(False)
    assert state.online is False
    assert driver.power_calls == ["on", "off"]


async def test_same_target_is_idempotent_without_dispatch():
    driver = FakeDriver(online=True)
    ctl = controller(driver)
    state = await ctl.power(True)
    assert state.online is True
    assert driver.power_calls == []


async def test_unknown_state_never_dispatches():
    driver = FakeDriver(online=None)
    ctl = controller(driver)
    with pytest.raises(UnknownPowerState, match="Unknown"):
        await ctl.power(True)
    assert driver.power_calls == []
    assert ctl.power_busy is False


async def test_second_power_fails_fast_while_busy():
    driver = FakeDriver(online=False)
    driver.power_gate = asyncio.Event()
    ctl = controller(driver)
    first = asyncio.create_task(ctl.power(True))
    while not driver.power_calls:
        await asyncio.sleep(0)
    with pytest.raises(PowerBusy):
        await ctl.power(False)
    driver.power_gate.set()
    await first
    assert ctl.power_busy is False


async def test_admission_deadline_expires_and_releases_reservation():
    driver = FakeDriver(online=False)
    ctl = controller(driver, power_queue_timeout=0.03)
    await ctl.lock.acquire()
    try:
        with pytest.raises(PowerTransitionFailed, match="expired"):
            await ctl.power(True)
    finally:
        ctl.lock.release()
    assert driver.power_calls == []
    assert ctl.power_busy is False


async def test_cancel_before_dispatch_sends_nothing():
    driver = FakeDriver(online=False)
    driver.probe_gate = asyncio.Event()
    ctl = controller(driver)
    task = asyncio.create_task(ctl.power(True))
    while driver.probe_calls == 0:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert driver.power_calls == []
    assert ctl.power_busy is False
    assert not ctl.lock.locked()


async def test_cancel_during_dispatch_hands_off_observation_only():
    driver = FakeDriver(online=False)
    driver.power_gate = asyncio.Event()
    ctl = controller(driver)
    task = asyncio.create_task(ctl.power(True))
    while not driver.power_calls:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The driver really did land the command; observation must confirm it.
    for _ in range(200):
        if not ctl.power_busy:
            break
        await asyncio.sleep(0.005)
    assert driver.power_calls == ["on"]
    assert ctl.state.online is True
    assert ctl.power_busy is False


async def test_dispatch_failure_keeps_reservation_until_observation_confirms():
    driver = FakeDriver(online=False)
    driver.fail_power = "send failed"
    ctl = controller(driver)
    with pytest.raises(PowerTransitionFailed, match="send failed"):
        await ctl.power(True)
    # power_on set online=True before failing, so confirmation succeeds.
    for _ in range(200):
        if not ctl.power_busy:
            break
        await asyncio.sleep(0.005)
    assert ctl.state.online is True
    assert ctl.power_busy is False


async def test_confirmation_timeout_reports_unknown_and_clears_busy():
    driver = FakeDriver(online=False)
    driver.no_effect = True
    ctl = controller(driver, transition_timeout=0.05)
    with pytest.raises(PowerTransitionFailed, match="not confirmed"):
        await ctl.power(True)
    assert ctl.state.online is None
    assert "not confirmed" in ctl.state.reason
    assert ctl.power_busy is False
    assert not ctl.lock.locked()


async def test_refresh_preserves_active_phase():
    driver = FakeDriver(online=True)
    ctl = controller(driver)
    ctl.state = DeviceState(online=None, phase="turning_on", last_confirmed=False)
    state = await ctl.refresh()
    assert state.phase == "turning_on"
    assert state.online is None
    assert state.transport_ready is True


async def test_probe_exception_is_unknown_and_keeps_last_confirmed():
    driver = FakeDriver(online=True)
    ctl = controller(driver)
    assert (await ctl.refresh()).last_confirmed is True

    async def broken():
        raise RuntimeError("bus gone")

    driver.probe = broken
    state = await ctl.refresh()
    assert state.online is None
    assert state.last_confirmed is True
    assert "RuntimeError" in state.reason


async def test_send_keys_normalizes_aliases_and_repeats():
    driver = FakeDriver(online=True)
    ctl = controller(driver)
    sent = await ctl.send_keys(["volup", "ok"], hold_ms=100, repeats=2, delay_ms=0)
    assert sent == ["volume_up", "ok", "volume_up", "ok"]
    assert driver.key_calls == [("volume_up", 100), ("ok", 100)] * 2
    assert driver.probe_calls == 4


async def test_power_key_requires_power_endpoint():
    ctl = controller(FakeDriver(online=True))
    with pytest.raises(PowerEndpointRequired):
        await ctl.send_keys(["power"])


async def test_unsupported_and_standby_keys_rejected():
    driver = FakeDriver(online=True, keys=("up",))
    ctl = controller(driver)
    with pytest.raises(UnknownKey):
        await ctl.send_keys(["down"])

    driver.online = False
    with pytest.raises(StandbyRejected):
        await ctl.send_keys(["up"])


async def test_driver_declared_extra_key_is_passed_through():
    driver = FakeDriver(online=True, keys=("up", "brand_extra"))
    ctl = controller(driver)
    sent = await ctl.send_keys(["brand_extra"])
    assert sent == ["brand_extra"]
    assert driver.key_calls == [("brand_extra", 80)]


async def test_keys_unknown_state_and_busy_rejected():
    driver = FakeDriver(online=None)
    ctl = controller(driver)
    with pytest.raises(UnknownPowerState):
        await ctl.send_keys(["up"])
    ctl.power_busy = True
    with pytest.raises(PowerBusy):
        await ctl.send_keys(["up"])


async def test_key_validation_rejects_bad_arguments():
    ctl = controller(FakeDriver(online=True))
    for kwargs in (
        {"hold_ms": 79},
        {"repeats": 0},
        {"delay_ms": -1},
    ):
        with pytest.raises(Exception):
            await ctl.send_keys(["up"], **kwargs)
    with pytest.raises(Exception):
        await ctl.send_keys([])
