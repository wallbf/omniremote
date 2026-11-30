"""Phase 1 interface skeleton for BLE beacon wake-up (Phase 2 vendors).

Some projectors (Dangbei, XGIMI and similar) are woken by a vendor-specific
BLE advertisement instead of an HID key.  The advertiser is intentionally
separate from the HID peripheral: one controller can only run one role at a
time, so Phase 2 will arbitrate between them in the BLE transport manager.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class BeaconAdvertisement:
    """A vendor payload plus optional local name."""

    payload: bytes
    name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.payload, bytes) or not self.payload:
            raise ValueError("Beacon payload must be non-empty bytes")
        if self.name is not None and not isinstance(self.name, str):
            raise ValueError("Beacon name must be a string")


def build_advertising_data(advertisement: BeaconAdvertisement) -> bytes:
    data = b"\x02\x01\x06" + advertisement.payload
    if advertisement.name:
        encoded = advertisement.name.encode("utf-8")
        data += bytes([len(encoded) + 1, 0x09]) + encoded
    if len(data) > 31:
        raise ValueError("Beacon advertising data exceeds the 31-byte legacy limit")
    return data


class BleBeaconAdvertiser(ABC):
    """Minimal contract Phase 2 drivers will implement."""

    @abstractmethod
    async def start(self, advertisement: BeaconAdvertisement, *, interval_ms: int = 100) -> None:
        raise NotImplementedError

    @abstractmethod
    async def stop(self) -> None:
        raise NotImplementedError

    @property
    @abstractmethod
    def advertising(self) -> bool:
        raise NotImplementedError


class BumbleBeaconAdvertiser(BleBeaconAdvertiser):
    """Skeleton that reuses a Bumble device supplied by the BLE manager.

    Phase 1 does not open a radio here.  A device factory is injected so the
    class remains fully testable offline and can be wired to the same
    ``LegacyHost``/``LegacyDevice`` ownership used by the HID peripheral.
    """

    def __init__(self, device_factory=None) -> None:
        self._device_factory = device_factory
        self._device = None

    async def start(self, advertisement: BeaconAdvertisement, *, interval_ms: int = 100) -> None:
        if type(interval_ms) is not int or not 20 <= interval_ms <= 10_000:
            raise ValueError("interval_ms must be an integer from 20 to 10000")
        data = build_advertising_data(advertisement)
        if self._device_factory is None:
            raise RuntimeError(
                "Phase 2 must inject a LegacyDevice factory; no radio is opened in Phase 1"
            )
        if self._device is not None:
            raise RuntimeError("Beacon advertiser already started")
        device = self._device_factory(data, interval_ms)
        self._device = device
        await device.power_on()
        await device.start_advertising(auto_restart=True)

    async def stop(self) -> None:
        if self._device is not None:
            await self._device.stop_advertising()
            self._device = None

    @property
    def advertising(self) -> bool:
        return bool(self._device is not None and self._device.is_advertising)
