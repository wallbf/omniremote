"""Linux BLE HID peripheral daemon.

This class owns the Bluetooth controller.  It preserves every hardware-level
protection from the verified implementation: legacy-only HCI, forbidden
extended-advertising opcodes, bounded HCI timeouts, BlueZ management takeover
with ioctl fallback, graceful controller restoration, a deadline-bounded
pairing window, secure-only bonding, private key storage, CCCD persistence and
an admission-gated key press with a guaranteed release.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import time
from typing import Iterable

from bumble import hci

from .application import Application, advertising_data
from .hci_linux import (
    LegacyDevice,
    LegacyHost,
    Management,
    UserChannel,
    adapter_index,
    force_device_down,
    make_device_config,
    restore_controller,
)
from .security import (
    SecureKeyStore,
    SecureManager,
    ensure_private_directory,
    local_irk,
    mac,
    persistent_identity,
    private_file,
    write_json,
)

LOG = logging.getLogger("omniremote.ble.peripheral")
REQUEST_TIMEOUT_MS = 5000


def _lock_directory(directory: Path):
    try:
        import fcntl
    except ImportError:  # Windows/offline unit tests do not own a controller.
        return None
    path = directory / "bumble.lock"
    if path.exists():
        stream = os.fdopen(private_file(path), "a")
    else:
        stream = os.fdopen(private_file(path, create=True), "a")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise RuntimeError("Bumble owns the controller lock; stop it first") from None
    return stream


class BleHidPeripheral:
    def __init__(
        self,
        *,
        state_dir: str | Path,
        peers: Iterable[str],
        device_name: str = "OmniRemote",
        adapter: str = "hci0",
        pair_window: int = 0,
        legacy_chip_compat: bool = True,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.peers = tuple(dict.fromkeys(mac(peer) for peer in peers))
        self.peer_set = frozenset(self.peers)
        self.device_name = device_name
        self.adapter = adapter
        self.adapter_index = adapter_index(adapter)
        self.pair_deadline = 0.0
        self.legacy_chip_compat = legacy_chip_compat
        self.device = None
        self.app = None
        self.transport = None
        self.connection = None
        self.authorized = False
        self.suspended = False
        self.stopping = asyncio.Event()
        self.press_lock = asyncio.Lock()
        self.press_waiters = 0
        self.address: str | None = None
        self.bonds = None
        self.subscriptions: dict[str, dict[str, str]] = {}
        self.before: dict[str, object] | None = None
        self.ready = False
        self.takeover: dict[str, object] | None = None
        self.failure: str | None = None
        self._pair_window_default = pair_window
        self._started = False
        self._closed = False
        self._runner: asyncio.Task | None = None
        self._lock_stream = None

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._started:
            return
        ensure_private_directory(self.state_dir)
        self.address = persistent_identity(self.state_dir)
        self.bonds = SecureKeyStore(
            namespace=self.address,
            filename=str(self.state_dir / "bumble-keys.json"),
        )
        if Path(self.bonds.filename).exists():
            os.close(private_file(Path(self.bonds.filename)))
        else:
            await self.bonds.save({self.address: {}})
        cccd_path = self.state_dir / "bumble-cccd.json"
        if cccd_path.exists():
            with os.fdopen(private_file(cccd_path), "r", encoding="utf-8") as stream:
                self.subscriptions = json.load(stream)
            if not isinstance(self.subscriptions, dict):
                raise RuntimeError("Invalid CCCD state file")
        self._lock_stream = _lock_directory(self.state_dir)
        try:
            await self._setup()
        except BaseException:
            await self._shutdown(restore=True)
            raise
        self._started = True
        self._runner = asyncio.create_task(self._supervise())

    async def _setup(self) -> None:
        mgmt = Management(self.adapter_index)
        try:
            self.before = await asyncio.to_thread(mgmt.info)
            write_json(self.state_dir / "bumble-controller-before.json", self.before)
            LOG.info(
                "Controller before takeover: %s",
                json.dumps(self.before, sort_keys=True),
            )
            try:
                await asyncio.to_thread(mgmt.command, 0x0005, b"\0")
                self.takeover = {"method": "mgmt_power_off", "ioctl_fallback_used": False}
            except (RuntimeError, OSError) as error:
                # Only settings commands run here; no key payload is in this error.
                # Never use an UP ioctl before the user-channel bind.
                LOG.warning("mgmt power off failed (%s); trying HCIDEVDOWN ioctl", error)
                await asyncio.to_thread(force_device_down, self.adapter_index)
                self.takeover = {
                    "method": "HCIDEVDOWN",
                    "ioctl_fallback_used": True,
                    "mgmt_error": str(error),
                }
                LOG.warning("HCIDEVDOWN ioctl succeeded; opening user channel")
            write_json(self.state_dir / "bumble-takeover.json", self.takeover)
        finally:
            mgmt.close()

        self.transport = UserChannel(self.adapter_index)
        config = make_device_config(
            self.address, self.device_name, advertising_data(self.device_name)
        )
        config.irk = local_irk(self.state_dir)
        host = LegacyHost(
            controller_source=self.transport,
            controller_sink=self.transport,
            on_timeout=self.on_hci_timeout,
        )
        self.device = LegacyDevice(config=config, host=host)
        self.device.keystore = self.bonds
        self.device.smp_manager = SecureManager(self.device, self)
        self.app = Application(self.device, self, self.device_name)
        self.device.on(self.device.EVENT_CONNECTION, self.on_connection)
        for entry in self.app.handles:
            LOG.info("GATT %s %s %s", entry["handle"], entry["name"], entry["uuid"])
        await self.device.power_on()
        if self._pair_window_default:
            self.pair_deadline = time.monotonic() + self._pair_window_default
        await self.device.start_advertising(
            auto_restart=True, own_address_type=hci.OwnAddressType.RANDOM
        )
        self.ready = True
        LOG.info(
            "Ready address=%s advertising=true mode=legacy pair_window=%s",
            self.address,
            self.pairing_open(),
        )

    async def _supervise(self) -> None:
        stop_task = asyncio.create_task(self.stopping.wait())
        try:
            completed, _ = await asyncio.wait(
                [stop_task, self.transport.terminated],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self.transport.terminated in completed and not self.stopping.is_set():
                self.failure = "HCI transport terminated unexpectedly"
                self.ready = False
                self.stopping.set()
        finally:
            stop_task.cancel()

    async def stop(self) -> None:
        if self._closed:
            return
        self.stopping.set()
        if self._runner is not None and not self._runner.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._runner), 10)
            except (TimeoutError, asyncio.CancelledError):
                self._runner.cancel()
                with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                    await self._runner
        await self._shutdown(restore=True)

    async def _shutdown(self, *, restore: bool) -> None:
        if self._closed:
            return
        self._closed = True
        self.ready = False
        self.stopping.set()
        if self.device is not None and self.transport is not None and not self.transport.closed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.device.stop_advertising(), 3)
        if self.transport is not None:
            self.transport.close()
        # Active presses see stopping and release before the HCI socket closes.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.press_lock.acquire(), 5)
            self.press_lock.release()
        if self._lock_stream is not None:
            self._lock_stream.close()
            self._lock_stream = None
        if not restore or self.before is None:
            return
        try:
            result = {
                "ok": True,
                **await restore_controller(self.before, index=self.adapter_index),
            }
        except Exception as error:  # noqa: BLE001 - record sanitized failure
            self.failure = "Controller restoration failed"
            write_json(
                self.state_dir / "bumble-stop-result.json",
                {"ok": False, "error": f"Controller restoration failed ({type(error).__name__})"},
            )
            return
        write_json(self.state_dir / "bumble-stop-result.json", result)
        LOG.info(
            "User channel closed; controller returned to BlueZ in %.3fs",
            result.get("seconds", 0),
        )

    def on_hci_timeout(self, opcode: int) -> None:
        self.failure = f"HCI command timeout opcode=0x{opcode:04x}"
        self.stopping.set()
        if self.transport is not None:
            self.transport.close()

    # ------------------------------------------------------------- pairing/security
    def pairing_open(self) -> bool:
        return time.monotonic() < self.pair_deadline

    def open_pairing_window(self, seconds: int) -> dict[str, object]:
        if type(seconds) is not int or not 0 <= seconds <= 3600:
            raise ValueError("seconds must be an integer from 0 to 3600")
        self.pair_deadline = time.monotonic() + seconds if seconds else 0.0
        return {
            "pairing_open": self.pairing_open(),
            "pair_window_remaining": max(0.0, round(self.pair_deadline - time.monotonic(), 1)),
        }

    def matches_peer(self, address: object) -> bool:
        try:
            return mac(str(address)) in self.peer_set
        except ValueError:
            return False

    async def remove_bond(self, address: str) -> None:
        if self.bonds is not None and await self.bonds.get(address):
            await self.bonds.delete(address)
        self.subscriptions.pop(address, None)
        write_json(self.state_dir / "bumble-cccd.json", self.subscriptions)

    def persist_subscriptions(self, connection) -> None:
        if (
            not self.authorized
            or connection is not self.connection
            or not connection.is_encrypted
            or not self.matches_peer(connection.peer_address)
        ):
            return
        subscribers = self.device.gatt_server.subscribers.get(connection, {})
        self.subscriptions[str(connection.peer_address)] = {
            str(characteristic.handle): subscribers.get(characteristic.handle, b"\0\0").hex()
            for characteristic in self.app.subscribable
        }
        write_json(self.state_dir / "bumble-cccd.json", self.subscriptions)

    def restore_subscriptions(self, connection) -> None:
        if not self.authorized or not connection.is_encrypted:
            return
        values = self.subscriptions.get(str(connection.peer_address), {})
        subscribers = self.device.gatt_server.subscribers.setdefault(connection, {})
        # Current-session writes take priority over the previous bonded session.
        for characteristic in self.app.subscribable:
            value = values.get(str(characteristic.handle), "0000")
            if value in ("0000", "0100", "0200"):
                subscribers.setdefault(characteristic.handle, bytes.fromhex(value))

    async def encrypted(self, connection) -> None:
        if connection is not self.connection:
            return
        if not connection.is_encrypted:
            self.authorized = False
            return
        self.authorized = self.matches_peer(connection.peer_address) and bool(
            await self.bonds.get(str(connection.peer_address))
        )
        self.restore_subscriptions(connection)

    def on_connection(self, connection) -> None:
        if self.connection is not None:
            self.spawn(connection.disconnect())
            return
        self.connection = connection
        self.authorized = False
        self.suspended = False
        connection.on(
            connection.EVENT_CONNECTION_ENCRYPTION_CHANGE,
            lambda: self.spawn(self.encrypted(connection)),
        )
        connection.on(
            connection.EVENT_DISCONNECTION,
            lambda reason: self.on_disconnection(connection, reason),
        )
        LOG.info("Incoming LE connection; awaiting bonded encryption or explicit pairing window")

    def on_disconnection(self, connection, reason: int) -> None:
        if connection is self.connection:
            self.connection = None
            self.authorized = False
            LOG.info(
                "Disconnected reason=0x%02x; connectable advertising resumes automatically",
                reason,
            )

    def spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)

        def done(future: asyncio.Task) -> None:
            if not future.cancelled() and future.exception() is not None:
                LOG.error("Bluetooth background operation failed; stopping safely")
                self.stopping.set()

        task.add_done_callback(done)
        return task

    # ------------------------------------------------------------------- press
    def cccd(self, report_id: int) -> str:
        if not self.connection or not self.app:
            return "0000"
        try:
            return self.device.gatt_server.read_cccd(
                self.connection, self.app.reports[report_id]
            ).hex()
        except Exception:  # noqa: BLE001 - status reporting must stay available
            return "0000"

    def press_gate(self, report_id: int) -> None:
        if not self.connection:
            raise RuntimeError("Not connected")
        if not self.connection.is_encrypted:
            raise RuntimeError("Connection is not encrypted")
        if not self.authorized:
            raise RuntimeError("Expected peer bond has not been verified")
        if self.suspended:
            raise RuntimeError("HID is suspended")
        if self.cccd(report_id) != "0100":
            raise RuntimeError(f"Report {report_id} CCCD notifications are not enabled")

    async def release_key(self, connection, report, up: bytes) -> None:
        report.value = up
        try:
            if (
                self.connection is not connection
                or not connection.is_encrypted
                or not self.authorized
            ):
                raise RuntimeError("Bonded encryption lost before release")
            # Bumble otherwise silently skips a notification when CCCD was disabled.
            await self.device.gatt_server.notify_subscriber(connection, report, up, force=True)
        except Exception:
            if self.connection is connection:
                self.authorized = False
            with contextlib.suppress(Exception):
                await asyncio.wait_for(connection.disconnect(), 3)
            raise RuntimeError("Key release failed; peer disconnect requested") from None

    async def press(
        self,
        key: str,
        hold_ms: int = 80,
        *,
        deadline: float | None = None,
        disconnected: asyncio.Event | None = None,
        expected_peer: str | None = None,
    ) -> dict[str, object]:
        from ...keys import reports_for, validate_hold_ms

        validate_hold_ms(hold_ms)
        report_id, down, up = reports_for(key)
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + REQUEST_TIMEOUT_MS / 1000
        if self.press_waiters >= 4:
            raise RuntimeError("Press queue full (4 waiting requests)")
        self.press_waiters += 1
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    await self.press_lock.acquire()
            except TimeoutError:
                raise RuntimeError("Press request expired before execution") from None
        finally:
            self.press_waiters -= 1
        try:
            if loop.time() >= deadline:
                raise RuntimeError("Press request expired before execution")
            if disconnected is not None and disconnected.is_set():
                raise RuntimeError("Press requester disconnected")
            if self.stopping.is_set():
                raise RuntimeError("Daemon is stopping")
            if expected_peer is not None:
                if not self.connection or not self.matches_peer(self.connection.peer_address):
                    raise RuntimeError("Active connection is for a different peer")
                if mac(str(self.connection.peer_address)) != mac(expected_peer):
                    raise RuntimeError("Active connection is for a different peer")
            self.press_gate(report_id)
            connection = self.connection
            report = self.app.reports[report_id]
            try:
                report.value = down
                await self.device.gatt_server.notify_subscriber(connection, report, down)
                try:
                    await asyncio.wait_for(self.stopping.wait(), hold_ms / 1000)
                except TimeoutError:
                    pass
            finally:
                report.value = up
                if self.connection is connection:
                    # A release must survive cancellation and precede the next
                    # key.  Do not gate it on suspend/CCCD changes after down.
                    release = asyncio.create_task(self.release_key(connection, report, up))
                    cancelled = False
                    while not release.done():
                        try:
                            await asyncio.shield(release)
                        except asyncio.CancelledError:
                            cancelled = True
                    release.result()
                    if cancelled:
                        raise asyncio.CancelledError
            if self.connection is not connection:
                raise RuntimeError("Disconnected before key release")
        finally:
            self.press_lock.release()
        return {"ok": True, "key": key, "report_id": report_id}

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, object]:
        return {
            "ok": True,
            "ready": self.ready,
            "transport": f"hci-socket:{self.adapter_index}",
            "adapter": self.adapter,
            "advertising_mode": "legacy",
            "legacy_chip_compat": self.legacy_chip_compat,
            "takeover": self.takeover,
            "hci_command_opcodes": (
                [f"0x{opcode:04x}" for opcode in sorted(self.transport.command_opcodes)]
                if self.transport
                else []
            ),
            "connected": self.connection is not None,
            "encrypted": bool(self.connection and self.connection.is_encrypted),
            "authorized_peer": self.authorized,
            "peers": list(self.peers),
            "active_peer": (
                str(self.connection.peer_address) if self.connection is not None else None
            ),
            "cccd": {str(i): self.cccd(i) for i in (1, 2)},
            "address": self.address,
            "address_type": "random_static",
            "pairing_open": self.pairing_open(),
            "pair_window_remaining": max(
                0.0, round(self.pair_deadline - time.monotonic(), 1)
            ),
            "advertising": bool(self.device and self.device.is_advertising),
            "suspended": self.suspended,
            "handles": self.app.handles if self.app else [],
            "advertising_hci_commands": (
                self.transport.adv_commands if self.transport else []
            ),
            "failure": self.failure,
        }

    def health(self) -> dict[str, object]:
        return {
            "ok": True,
            "ready": self.ready,
            "adapter": self.adapter,
            "connected": self.connection is not None,
            "encrypted": bool(self.connection and self.connection.is_encrypted),
            "authorized_peer": self.authorized,
            "pairing_open": self.pairing_open(),
            "cccd": {str(i): self.cccd(i) for i in (1, 2)},
            "advertising": bool(self.device and self.device.is_advertising),
            "failure": self.failure,
        }
