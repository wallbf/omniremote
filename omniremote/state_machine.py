"""Serial, idempotent power state machine with safe cancellation.

This is a vendor-neutral port of the power logic that was validated against
real hardware.  The invariants are deliberately preserved:

* one serial lock per device and fail-fast ``power_busy`` admission;
* a five second admission deadline for power requests;
* a twenty second post-dispatch confirmation window;
* confirmation only *observes*; it never sends a second power command;
* cancellation during dispatch hands the lock to an observation-only task.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import time
from typing import Any, Awaitable, Callable, Iterable

from .drivers.base import DeviceDriver, ProbeResult
from .errors import (
    OmniRemoteError,
    PowerBusy,
    PowerEndpointRequired,
    PowerTransitionFailed,
    StandbyRejected,
    UnknownKey,
    UnknownPowerState,
)
from .keys import (
    normalize_key,
    validate_delay_ms,
    validate_hold_ms,
    validate_repeats,
)

POWER_BUSY_MESSAGE = "A power transition is already in progress for this device"


@dataclass(frozen=True)
class DeviceState:
    online: bool | None = None
    reason: str = ""
    phase: str | None = None
    last_confirmed: bool | None = None
    transport_ready: bool = False
    ble_connected: bool = False
    ble_encrypted: bool = False
    ble_authorized: bool = False
    last_seen: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "online": self.online,
            "reason": self.reason,
            "phase": self.phase,
            "last_confirmed": self.last_confirmed,
            "transport_ready": self.transport_ready,
            "ble": {
                "connected": self.ble_connected,
                "encrypted": self.ble_encrypted,
                "authorized_peer": self.ble_authorized,
            },
            "last_seen": self.last_seen,
        }


class DeviceController:
    """Owns one device's command queue and power transition."""

    def __init__(
        self,
        driver: DeviceDriver,
        *,
        power_queue_timeout: float = 5.0,
        transition_timeout: float = 20.0,
        poll_interval: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.driver = driver
        self.state = DeviceState()
        self.lock = asyncio.Lock()
        self.power_task: asyncio.Task | None = None
        self.power_busy = False
        self.power_queue_timeout = power_queue_timeout
        self.transition_timeout = transition_timeout
        self.poll_interval = poll_interval
        self._clock = clock
        self._sleep = sleep
        self._state_changed: Callable[[DeviceState], None] | None = None

    def set_state_listener(self, listener: Callable[[DeviceState], None] | None) -> None:
        self._state_changed = listener

    def publish_state(self, state: DeviceState) -> DeviceState:
        self.state = state
        if self._state_changed is not None:
            self._state_changed(state)
        return state

    async def observe(self) -> DeviceState:
        try:
            probe = await self.driver.probe()
        except OmniRemoteError as error:
            probe = ProbeResult(None, error.message)
        except Exception as error:  # noqa: BLE001 - never leak vendor internals
            probe = ProbeResult(None, f"Probe failed ({type(error).__name__})")
        if not isinstance(probe, ProbeResult):
            probe = ProbeResult(None, "Driver returned an invalid probe result")
        last_confirmed = self.state.last_confirmed
        if probe.online is not None:
            last_confirmed = probe.online
        return DeviceState(
            online=probe.online,
            reason=probe.reason,
            phase=None,
            last_confirmed=last_confirmed,
            transport_ready=probe.transport_ready,
            ble_connected=probe.ble_connected,
            ble_encrypted=probe.ble_encrypted,
            ble_authorized=probe.ble_authorized,
            last_seen=self._clock() if probe.online is not None else self.state.last_seen,
        )

    async def refresh(self) -> DeviceState:
        observed = await self.observe()
        if self.state.phase:
            # Do not erase an active transition with a plain poll.
            self.state = replace(
                self.state,
                transport_ready=observed.transport_ready,
                ble_connected=observed.ble_connected,
                ble_encrypted=observed.ble_encrypted,
                ble_authorized=observed.ble_authorized,
                last_seen=observed.last_seen,
            )
        else:
            self.state = observed
        return self.state

    def unknown_power(self, reason: str) -> DeviceState:
        return self.publish_state(
            replace(
                self.state,
                online=None,
                reason=reason,
                phase=None,
                last_confirmed=self.state.last_confirmed,
            )
        )

    def start_confirmation(self, target: bool, deadline: float) -> asyncio.Task:
        task = asyncio.create_task(self.confirm_power(target, deadline))
        self.power_task = task
        task.add_done_callback(
            lambda finished: finished.exception() if not finished.cancelled() else None
        )
        return task

    async def power(self, target: bool) -> DeviceState:
        if self.power_busy:
            raise PowerBusy(POWER_BUSY_MESSAGE)
        if type(target) is not bool:
            raise OmniRemoteError("Power requires an explicit on/off target")
        # Reserve before any await so a second request can never join this one.
        self.power_busy = True
        self.power_task = None
        owner = asyncio.current_task()
        acquired = False
        handed_off = False
        loop = asyncio.get_running_loop()
        admission_deadline = loop.time() + self.power_queue_timeout
        try:
            try:
                async with asyncio.timeout_at(admission_deadline):
                    await self.lock.acquire()
                    acquired = True
                    self.publish_state(await self.observe())
            except TimeoutError:
                self.unknown_power("Power request expired before send")
                raise PowerTransitionFailed(self.state.reason) from None
            if owner is not None and owner.cancelling():
                raise asyncio.CancelledError
            if loop.time() >= admission_deadline:
                raise PowerTransitionFailed("Power request expired before send")
            if self.state.online is None:
                raise UnknownPowerState(f"Unknown device state: {self.state.reason}")
            if self.state.online == target:
                return self.state

            transition_deadline = loop.time() + self.transition_timeout
            confirmed = self.state
            self.publish_state(
                replace(self.state, online=None,
                        phase="turning_on" if target else "turning_off")
            )
            if owner is not None and owner.cancelling():
                self.publish_state(confirmed)
                raise asyncio.CancelledError
            if loop.time() >= admission_deadline:
                self.unknown_power("Power request expired before send")
                raise PowerTransitionFailed(self.state.reason)
            try:
                async with asyncio.timeout_at(transition_deadline):
                    if target:
                        await self.driver.power_on()
                    else:
                        await self.driver.power_off()
            except asyncio.CancelledError:
                # Dispatch was entered: delivery may already have happened.
                # Only observation may outlive the caller; never re-send.
                self.start_confirmation(target, transition_deadline)
                acquired = False
                handed_off = True
                raise
            except Exception as error:  # noqa: BLE001 - command may have landed
                reason = (
                    f"Power transition not confirmed within {self.transition_timeout:g}s"
                    if isinstance(error, TimeoutError)
                    else str(error)
                )
                self.publish_state(replace(self.state, reason=reason))
                self.start_confirmation(target, transition_deadline)
                acquired = False
                handed_off = True
                raise PowerTransitionFailed(f"Unknown device state: {reason}") from None

            confirmation = self.start_confirmation(target, transition_deadline)
            acquired = False
            handed_off = True
            await asyncio.shield(confirmation)
            return self.state
        finally:
            if acquired:
                self.lock.release()
            if not handed_off:
                self.power_busy = False

    async def confirm_power(self, target: bool, deadline: float) -> None:
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    observed = await self.observe()
                    if observed.online is target:
                        self.publish_state(observed)
                        return
                    await self._sleep(self.poll_interval)
        except asyncio.CancelledError:
            self.unknown_power("Power confirmation cancelled")
            raise
        except (OmniRemoteError, TimeoutError) as error:
            reason = (
                f"Power transition not confirmed within {self.transition_timeout:g}s"
                if isinstance(error, TimeoutError)
                else str(error)
            )
            self.unknown_power(reason)
            raise PowerTransitionFailed(f"Unknown device state: {reason}") from None
        finally:
            self.lock.release()
            self.power_busy = False

    async def send_keys(
        self,
        keys: str | Iterable[str],
        *,
        hold_ms: int = 80,
        repeats: int = 1,
        delay_ms: int = 400,
    ) -> list[str]:
        sequence = [keys] if isinstance(keys, str) else list(keys)
        if not sequence:
            raise OmniRemoteError("At least one key is required")
        supported = set(self.driver.capabilities().supported_keys)
        normalized: list[str] = []
        for key in sequence:
            if not isinstance(key, str) or not key.strip():
                raise UnknownKey("Key names must be non-empty strings")
            try:
                canonical = normalize_key(key)
            except UnknownKey:
                # Drivers may declare brand-specific extra keys.  Only accept
                # them when that exact driver advertised the key.
                if key.strip() in supported:
                    canonical = key.strip()
                else:
                    raise
            normalized.append(canonical)
        validate_hold_ms(hold_ms)
        validate_repeats(repeats)
        validate_delay_ms(delay_ms)
        for key in normalized:
            if key == "power":
                raise PowerEndpointRequired(
                    "Use POST /v1/devices/{id}/power so power changes stay idempotent"
                )
            if key not in supported:
                raise UnknownKey(f"Key {key!r} is not supported by this device")
        if self.power_busy:
            raise PowerBusy("Power transition in progress; key rejected")

        sent: list[str] = []
        async with self.lock:
            expanded = normalized * repeats
            for index, key in enumerate(expanded):
                self.publish_state(await self.observe())
                if self.state.online is None:
                    raise UnknownPowerState(f"Unknown device state: {self.state.reason}")
                if self.state.online is False:
                    raise StandbyRejected("Device is in confirmed standby; only power is allowed")
                await self.driver.send_key(key, hold_ms)
                self.state = replace(self.state, transport_ready=True)
                sent.append(key)
                if index < len(expanded) - 1:
                    await asyncio.sleep(delay_ms / 1000)
        return sent
