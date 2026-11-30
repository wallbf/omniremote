"""Multi-device lifecycle, state ownership and API-facing snapshots."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

from . import __version__
from .config import AppConfig, DeviceConfig
from .drivers.base import DeviceDriver
from .drivers.registry import create_driver
from .errors import PairingWindowUnsupported, UnknownDevice
from .state_machine import DeviceController, DeviceState


class DeviceManager:
    def __init__(
        self,
        config: AppConfig,
        *,
        ble: Any = None,
        driver_factory: Callable[[DeviceConfig, Any], DeviceDriver] = create_driver,
    ) -> None:
        self.config = config
        self._ble = ble
        self._owns_ble = ble is None
        self._driver_factory = driver_factory
        self.controllers: dict[str, DeviceController] = {}
        self.started = False
        self.started_at: float | None = None

    @property
    def ble(self) -> Any:
        return self._ble

    async def start(self) -> None:
        if self.started:
            return
        if self._ble is None and self.config.ble.enabled and self.config.ble_peers:
            from .transports.ble.peripheral import BleHidPeripheral

            self._ble = BleHidPeripheral(
                state_dir=self.config.ble.state_dir,
                peers=self.config.ble_peers,
                device_name=self.config.ble.device_name,
                adapter=self.config.ble.adapter,
                pair_window=self.config.ble.pair_window,
                legacy_chip_compat=self.config.ble.legacy_chip_compat,
            )
            await self._ble.start()
        try:
            for device in self.config.devices:
                driver = self._driver_factory(device, self._ble)
                self.controllers[device.id] = DeviceController(driver)
        except BaseException:
            await self._stop_ble()
            raise
        self.started = True
        self.started_at = time.monotonic()

    async def _stop_ble(self) -> None:
        if self._ble is not None and self._owns_ble:
            await self._ble.stop()
            self._ble = None

    async def stop(self) -> None:
        if not self.started:
            await self._stop_ble()
            return
        for controller in self.controllers.values():
            try:
                await controller.driver.close()
            except Exception:  # noqa: BLE001 - shutdown is best effort
                pass
        self.controllers.clear()
        await self._stop_ble()
        self.started = False

    def controller(self, device_id: str) -> DeviceController:
        try:
            return self.controllers[device_id]
        except KeyError:
            raise UnknownDevice(f"Unknown device: {device_id}") from None

    def _device_config(self, device_id: str) -> DeviceConfig:
        try:
            return self.config.device(device_id)
        except Exception:
            raise UnknownDevice(f"Unknown device: {device_id}") from None

    def snapshot(self, device_id: str) -> dict[str, Any]:
        config = self._device_config(device_id)
        controller = self.controller(device_id)
        state: DeviceState = controller.state
        capabilities = controller.driver.capabilities()
        return {
            "id": config.id,
            "name": config.name,
            "driver": config.driver,
            "supported_keys": list(capabilities.supported_keys),
            "capabilities": capabilities.as_dict(),
            "online": state.online,
            "phase": state.phase,
            "reason": state.reason,
            "last_confirmed": state.last_confirmed,
            "transport_ready": state.transport_ready,
            "available": state.online is not None or state.transport_ready,
            "ble": {
                "peer_configured": config.ble is not None,
                "connected": state.ble_connected,
                "encrypted": state.ble_encrypted,
                "authorized_peer": state.ble_authorized,
            },
            "state": state.as_dict(),
        }

    async def refresh(self, device_id: str) -> dict[str, Any]:
        await self.controller(device_id).refresh()
        return self.snapshot(device_id)

    async def list_devices(self, *, refresh: bool = True) -> list[dict[str, Any]]:
        if refresh:
            await asyncio.gather(
                *(controller.refresh() for controller in self.controllers.values()),
                return_exceptions=True,
            )
        return [self.snapshot(device.id) for device in self.config.devices]

    async def power(self, device_id: str, target: bool) -> dict[str, Any]:
        await self.controller(device_id).power(target)
        return self.snapshot(device_id)

    async def send_keys(
        self,
        device_id: str,
        keys: list[str],
        *,
        hold_ms: int,
        repeats: int,
        delay_ms: int,
    ) -> dict[str, Any]:
        sent = await self.controller(device_id).send_keys(
            keys, hold_ms=hold_ms, repeats=repeats, delay_ms=delay_ms
        )
        return {"sent": sent, "device": self.snapshot(device_id)}

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "uptime_s": (
                round(time.monotonic() - self.started_at, 3)
                if self.started_at is not None
                else 0
            ),
            "devices": len(self.controllers),
            "ble": (
                self._ble.health()
                if self._ble is not None and hasattr(self._ble, "health")
                else None
            ),
        }

    def pairing_window(self, seconds: int) -> dict[str, Any]:
        if self._ble is None or not hasattr(self._ble, "open_pairing_window"):
            raise PairingWindowUnsupported("BLE transport is not enabled")
        window = self._ble.open_pairing_window(seconds)
        return {"ok": True, **window}
