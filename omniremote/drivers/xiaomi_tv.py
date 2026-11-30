"""Xiaomi/Redmi Android TV driver using BLE HID plus the local :6095 API."""

from __future__ import annotations

from typing import Any

from ..config import DeviceConfig, LanConfig
from ..errors import ConfigError, TransportUnavailable
from ..keys import STANDARD_KEYS, normalize_key, validate_hold_ms
from ..transports.lan.http_client import LanHttpClient, LanRefused, LanUnavailable
from .base import DeviceDriver, DriverCapabilities, ProbeResult

POWER_HOLD_MS = 80


class XiaomiTvDriver(DeviceDriver):
    driver_name = "xiaomi_tv"

    def __init__(
        self,
        device: DeviceConfig,
        ble: Any = None,
        *,
        http: Any = None,
        wake_key: str = "power",
    ) -> None:
        super().__init__(device.id, device.name)
        if device.ble is None:
            raise ConfigError(
                f"Device {device.id}: xiaomi_tv requires ble.peer_address for wake/control"
            )
        self.ble = ble
        self.peer = device.ble.peer_address
        self.lan: LanConfig | None = device.lan
        self.wake_key = normalize_key(wake_key)
        self._http = http if http is not None else (
            LanHttpClient(self.lan.timeout) if self.lan else None
        )

    def capabilities(self) -> DriverCapabilities:
        keys = tuple(STANDARD_KEYS) + ("wakeup", "sleep")
        return DriverCapabilities(
            supported_keys=keys,
            power_on=True,
            power_off=True,
            exact_probe=self.lan is not None,
            transport="ble_hid+lan" if self.lan else "ble_hid",
        )

    def _ble_health(self) -> dict[str, Any]:
        if self.ble is None:
            return {}
        try:
            value = self.ble.health()
            return value if isinstance(value, dict) else {}
        except Exception:  # noqa: BLE001 - health must never break probing
            return {}

    async def probe(self) -> ProbeResult:
        health = self._ble_health()
        common = dict(
            transport_ready=bool(health.get("connected") and health.get("encrypted")),
            ble_connected=bool(health.get("connected")),
            ble_encrypted=bool(health.get("encrypted")),
            ble_authorized=bool(health.get("authorized_peer")),
        )
        if self.lan is None or self._http is None:
            return ProbeResult(
                None,
                "No LAN probe configured; power state is unknown while BLE is the only link",
                **common,
            )
        url = f"http://{self.lan.host}:{self.lan.port}/request?action=isalive"
        try:
            reply = await self._http.get_json(url)
            if isinstance(reply, dict) and reply.get("status") == 0:
                return ProbeResult(True, "", **common)
            return ProbeResult(None, "isalive returned an invalid response", **common)
        except LanRefused:
            if health.get("connected") is True and health.get("encrypted") is True:
                return ProbeResult(
                    False,
                    "LAN refused, and the BLE link is connected and encrypted, so the TV is in standby",
                    **common,
                )
            return ProbeResult(
                None,
                "LAN refused, but BLE is not connected and encrypted",
                **common,
            )
        except LanUnavailable as error:
            return ProbeResult(None, error.message, **common)

    def _require_ble(self) -> None:
        if self.ble is None:
            raise TransportUnavailable("BLE transport is not enabled")

    async def power_on(self) -> None:
        self._require_ble()
        await self.ble.press(self.wake_key, POWER_HOLD_MS, expected_peer=self.peer)

    async def power_off(self) -> None:
        if self.lan is not None and self._http is not None:
            url = (
                f"http://{self.lan.host}:{self.lan.port}"
                "/controller?action=keyevent&keycode=power"
            )
            reply = await self._http.get_json(url)
            if not isinstance(reply, dict) or reply.get("status") != 0:
                raise TransportUnavailable("TV rejected the HTTP power request")
            return
        # Pure-BLE fallback.  It is a toggle, so the state machine will keep the
        # device unknown until a probe can confirm the result.
        self._require_ble()
        await self.ble.press("power", POWER_HOLD_MS, expected_peer=self.peer)

    async def send_key(self, key: str, hold_ms: int) -> None:
        canonical = normalize_key(key)
        validate_hold_ms(hold_ms)
        self._require_ble()
        await self.ble.press(canonical, hold_ms, expected_peer=self.peer)

    async def close(self) -> None:
        if self._http is not None:
            close = getattr(self._http, "close", None)
            if close is not None:
                await close()
