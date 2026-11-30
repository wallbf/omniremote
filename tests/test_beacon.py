import pytest

from omniremote.transports.ble.beacon import (
    BeaconAdvertisement,
    BleBeaconAdvertiser,
    BumbleBeaconAdvertiser,
    build_advertising_data,
)


def test_beacon_advertisement_validation():
    with pytest.raises(ValueError):
        BeaconAdvertisement(b"")
    with pytest.raises(ValueError):
        BeaconAdvertisement(b"x", name=1)


def test_build_advertising_data_flags_payload_and_name():
    advertisement = BeaconAdvertisement(b"\x34\x12\x01\x02", "Projector")
    data = build_advertising_data(advertisement)
    assert data[:3] == b"\x02\x01\x06"
    assert data[3:7] == b"\x34\x12\x01\x02"
    assert b"\x09Projector" in data
    assert len(data) <= 31


def test_build_advertising_data_rejects_oversize():
    with pytest.raises(ValueError):
        build_advertising_data(BeaconAdvertisement(b"x" * 30, "y" * 10))


def test_beacon_interface_cannot_be_instantiated():
    with pytest.raises(TypeError):
        BleBeaconAdvertiser()


async def test_bumble_beacon_skeleton_uses_injected_device():
    created = {}

    class FakeDevice:
        is_advertising = False

        async def power_on(self):
            created["power"] = True

        async def start_advertising(self, **kwargs):
            self.is_advertising = True
            created["start"] = kwargs

        async def stop_advertising(self):
            self.is_advertising = False

    advertiser = BumbleBeaconAdvertiser(
        device_factory=lambda data, interval: FakeDevice()
    )
    await advertiser.start(BeaconAdvertisement(b"\x34\x12"), interval_ms=100)
    assert advertiser.advertising is True
    assert created["power"] is True
    await advertiser.stop()
    assert advertiser.advertising is False


async def test_bumble_beacon_skeleton_requires_factory():
    with pytest.raises(RuntimeError, match="Phase 2"):
        await BumbleBeaconAdvertiser().start(BeaconAdvertisement(b"\x34\x12"))
