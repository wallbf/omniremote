"""Driver contract shared by every vendor implementation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of a reachability probe.

    ``online is None`` means the state is genuinely unknown.  Drivers must not
    guess: false is reserved for confirmed standby.
    """

    online: bool | None
    reason: str = ""
    transport_ready: bool = False
    ble_connected: bool = False
    ble_encrypted: bool = False
    ble_authorized: bool = False


@dataclass(frozen=True)
class DriverCapabilities:
    supported_keys: tuple[str, ...]
    power_on: bool = True
    power_off: bool = True
    exact_probe: bool = False
    transport: str = "ble"

    def as_dict(self) -> dict[str, Any]:
        return {
            "supported_keys": list(self.supported_keys),
            "power": {
                "on": self.power_on,
                "off": self.power_off,
                "exact_probe": self.exact_probe,
            },
            "transport": self.transport,
        }


class DeviceDriver(ABC):
    """A vendor driver provides four atomic operations.

    Serialization, power idempotency, admission deadlines and confirmation
    windows belong to :class:`omniremote.state_machine.DeviceController` and
    must not be reimplemented per driver.
    """

    driver_name = "base"

    def __init__(self, device_id: str, name: str) -> None:
        self.device_id = device_id
        self.name = name

    @abstractmethod
    def capabilities(self) -> DriverCapabilities:
        raise NotImplementedError

    @abstractmethod
    async def probe(self) -> ProbeResult:
        raise NotImplementedError

    @abstractmethod
    async def power_on(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def power_off(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def send_key(self, key: str, hold_ms: int) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        """Release driver-owned resources.  Safe to call more than once."""

    def description(self) -> dict[str, Any]:
        return {
            "driver": self.driver_name,
            "capabilities": self.capabilities().as_dict(),
        }
