"""Driver registry used by the manager."""

from __future__ import annotations

from typing import Any, Callable

from ..config import DeviceConfig
from ..errors import ConfigError
from .base import DeviceDriver

DriverFactory = Callable[[DeviceConfig, Any], DeviceDriver]
DRIVERS: dict[str, DriverFactory] = {}


def register_driver(name: str, factory: DriverFactory) -> None:
    if not name:
        raise ValueError("Driver name must not be empty")
    DRIVERS[name] = factory


def create_driver(device: DeviceConfig, ble: Any = None) -> DeviceDriver:
    try:
        factory = DRIVERS[device.driver]
    except KeyError:
        raise ConfigError(
            f"Device {device.id}: unknown driver {device.driver!r}; "
            f"available: {', '.join(sorted(DRIVERS))}"
        ) from None
    return factory(device, ble)


def _xiaomi(device: DeviceConfig, ble: Any) -> DeviceDriver:
    from .xiaomi_tv import XiaomiTvDriver

    return XiaomiTvDriver(device, ble)


register_driver("xiaomi_tv", _xiaomi)
