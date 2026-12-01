"""Linux HCI transport with the verified rtl8723bs / BlueZ safeguards."""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import ctypes
import logging
import os
import re
import socket
import struct
import subprocess
import time

from bumble import hci
from bumble.device import Device, DeviceConfiguration
from bumble.host import Host
from bumble.transport.common import ParserSource

LOG = logging.getLogger("omniremote.ble.hci")

ADV_OPCODES = {0x2005, 0x2006, 0x2008, 0x2009, 0x200A}
# No extended or periodic advertising/scanning, including capability probes.
# rtl8723bs can hang on these despite claiming support.
FORBIDDEN_HCI_OPCODES = frozenset(range(0x2035, 0x2043))
HCI_COMMAND_TIMEOUT = 5.0
HCIDEVDOWN = 0x400448CA
ADAPTER_PATTERN = re.compile(r"^hci(\d+)$")

AF_BLUETOOTH = getattr(socket, "AF_BLUETOOTH", 31)
SOCK_NONBLOCK = getattr(socket, "SOCK_NONBLOCK", 0x800)
BTPROTO_HCI = getattr(socket, "BTPROTO_HCI", 1)
HCI_DEV_NONE = getattr(socket, "HCI_DEV_NONE", 0xFFFF)
HCI_CHANNEL_CONTROL = getattr(socket, "HCI_CHANNEL_CONTROL", 3)
HCI_CHANNEL_USER = getattr(socket, "HCI_CHANNEL_USER", 1)


def adapter_index(name: str) -> int:
    """Return the controller index encoded in a name such as ``hci1``."""
    match = ADAPTER_PATTERN.fullmatch(name)
    if match is None:
        raise ValueError("Expected an adapter name such as hci0")
    return int(match.group(1))


def bind_hci_channel(sock: socket.socket, dev_id: int, channel: int) -> None:
    """Bind an HCI socket to (dev_id, channel), supporting Python 3.11/3.12 via libc."""
    try:
        sock.bind((dev_id, channel))
        return
    except (OSError, ValueError) as error:
        if "wrong format" not in str(error).lower():
            raise
    addr = struct.pack("=HHH", AF_BLUETOOTH, dev_id, channel)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.bind.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.bind.restype = ctypes.c_int
    if libc.bind(sock.fileno(), addr, len(addr)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def force_device_down(index: int = 0) -> None:
    """Explicitly authorized fallback: ioctl takes the device index, not a buffer."""
    import fcntl

    with socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI) as control:
        fcntl.ioctl(control.fileno(), HCIDEVDOWN, index)


class LegacyHost(Host):
    """Bumble host with bounded HCI commands and a fail-closed policy."""

    def __init__(self, *args: object, on_timeout=None, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.on_timeout = on_timeout
        self.command_failed = False

    def supports_command(self, opcode: int) -> bool:
        return opcode not in FORBIDDEN_HCI_OPCODES and super().supports_command(opcode)

    async def _send_command(self, command, response_timeout=None):
        if self.command_failed:
            raise RuntimeError("HCI host stopped after command timeout")
        if command.op_code in FORBIDDEN_HCI_OPCODES:
            raise RuntimeError(
                f"Extended advertising/scanning opcode=0x{command.op_code:04x} prohibited"
            )
        timeout = (
            min(HCI_COMMAND_TIMEOUT, response_timeout)
            if response_timeout is not None
            else HCI_COMMAND_TIMEOUT
        )
        try:
            # Bound semaphore waits too; Host.reset() otherwise has no timeout.
            async with asyncio.timeout(timeout):
                return await super()._send_command(command, timeout)
        except TimeoutError:
            self.command_failed = True
            LOG.error("HCI command timeout opcode=0x%04x; shutting down safely", command.op_code)
            if self.on_timeout:
                self.on_timeout(command.op_code)
            raise RuntimeError(f"HCI command timeout opcode=0x{command.op_code:04x}") from None


class LegacyDevice(Device):
    @property
    def supports_le_extended_advertising(self) -> bool:
        # This also selects legacy connection-complete and reconnect handling.
        return False

    @property
    def supports_le_periodic_advertising(self) -> bool:
        return False


class Management:
    """Only controller settings; never decode or log key events."""

    def __init__(self, index: int = 0) -> None:
        self.index = index
        self.sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
        try:
            bind_hci_channel(self.sock, HCI_DEV_NONE, HCI_CHANNEL_CONTROL)
        except BaseException:
            self.sock.close()
            raise

    def close(self) -> None:
        self.sock.close()

    def command(
        self,
        opcode: int,
        payload: bytes = b"",
        index: int | None = None,
        timeout: int = 8,
    ) -> bytes:
        if index is None:
            index = getattr(self, "index", 0)
        self.sock.sendall(struct.pack("<HHH", opcode, index, len(payload)) + payload)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.sock.settimeout(max(0.01, deadline - time.monotonic()))
            packet = self.sock.recv(65541)
            if len(packet) < 9:
                continue
            event, idx, length = struct.unpack_from("<HHH", packet)
            if idx != index or event not in (1, 2) or len(packet) != length + 6:
                continue
            completed, code = struct.unpack_from("<HB", packet, 6)
            if completed != opcode:
                continue
            if code:
                raise RuntimeError(f"mgmt opcode=0x{opcode:04x} status=0x{code:02x}")
            if event == 1:
                return packet[9:]
        raise TimeoutError(f"mgmt opcode=0x{opcode:04x} timed out")

    def info(self) -> dict[str, object]:
        value = self.command(0x0004)
        if len(value) != 280:
            raise RuntimeError("Invalid controller information length")
        supported, current = struct.unpack_from("<II", value, 9)
        return {
            "index": getattr(self, "index", 0),
            "address": ":".join(f"{x:02X}" for x in value[:6][::-1]),
            "supported_settings": f"0x{supported:08x}",
            "current_settings": f"0x{current:08x}",
            "powered": bool(current & 1),
            "bredr": bool(current & 0x80),
            "le": bool(current & 0x200),
            "privacy": bool(current & 0x2000),
        }


async def wait_for_bluez(
    timeout: int = 30,
    expected_address: str | None = None,
    index: int = 0,
) -> dict[str, object]:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        result = await asyncio.to_thread(
            subprocess.run,
            ["bluetoothctl", "list"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if result.returncode == 0 and any(
            line.startswith("Controller ")
            and (
                expected_address is None
                or line.split()[1].upper() == expected_address.upper()
            )
            for line in result.stdout.splitlines()
        ):
            return {
                "bluez_returned": True,
                "seconds": round(time.monotonic() - started, 3),
                "bluetoothctl_list": result.stdout.strip(),
            }
        await asyncio.sleep(0.25)
    raise RuntimeError(
        f"hci{index} did not return to bluetoothctl list within 30 seconds"
    )


async def restore_controller(
    before: dict[str, object] | None = None,
    release: bool = False,
    index: int = 0,
) -> dict[str, object]:
    """After closing the user channel, restore power; release restores policy."""
    mgmt = Management(index)
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                await asyncio.to_thread(mgmt.info)
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.2)
        if release:
            # These temporary changes predate the engine, so a saved snapshot
            # alone is not the user's requested original controller policy.
            await asyncio.to_thread(mgmt.command, 0x0005, b"\0")
            try:
                await asyncio.to_thread(mgmt.command, 0x002B, bytes(6))
                await asyncio.to_thread(mgmt.command, 0x002F, bytes(17))
                await asyncio.to_thread(mgmt.command, 0x002A, b"\x01")
            finally:
                await asyncio.to_thread(mgmt.command, 0x0005, b"\x01")
        elif before is not None:
            await asyncio.to_thread(mgmt.command, 0x0005, bytes([int(before["powered"])]))
        info = await asyncio.to_thread(mgmt.info)
        if release and (not info["powered"] or not info["bredr"] or info["privacy"]):
            raise RuntimeError("Controller release settings verification failed")
    finally:
        mgmt.close()
    return {
        "controller": info,
        **await wait_for_bluez(expected_address=info["address"], index=index),
    }


class UserChannel(ParserSource):
    """hci-socket transport using the Linux/Python native sockaddr API."""

    def __init__(self, index: int = 0) -> None:
        super().__init__()
        self.index = index
        self.loop = asyncio.get_running_loop()
        self.queue: deque[bytes] = deque()
        self.closed = False
        self.adv_commands: list[dict[str, object]] = []
        self.command_opcodes: set[int] = set()
        self.socket = socket.socket(
            AF_BLUETOOTH,
            socket.SOCK_RAW | SOCK_NONBLOCK,
            BTPROTO_HCI,
        )
        try:
            bind_hci_channel(self.socket, index, HCI_CHANNEL_USER)
            self.loop.add_reader(self.socket.fileno(), self.receive)
        except BaseException:
            self.socket.close()
            raise

    def receive(self) -> None:
        try:
            while True:
                packet = self.socket.recv(65540)
                if not packet:
                    raise ConnectionError("HCI user channel closed")
                # Record only advertising opcodes and status, never packets.
                if len(packet) >= 7 and packet[:2] == b"\x04\x0e":
                    opcode = int.from_bytes(packet[4:6], "little")
                    if opcode in ADV_OPCODES:
                        self.adv_commands.append(
                            {"opcode": f"0x{opcode:04x}", "status": packet[6]}
                        )
                        self.adv_commands = self.adv_commands[-24:]
                        LOG.info(
                            "advertising HCI command opcode=0x%04x status=0x%02x",
                            opcode,
                            packet[6],
                        )
                self.parser.feed_data(packet)
        except BlockingIOError:
            pass
        except Exception:
            # No exception payload: parser errors can embed packet contents.
            LOG.error("HCI transport failed; closing user channel")
            self.close()

    def on_packet(self, packet: bytes) -> None:
        if self.closed:
            raise ConnectionError("HCI user channel is closed")
        if len(packet) >= 4 and packet[0] == 1:
            opcode = int.from_bytes(packet[1:3], "little")
            if opcode in FORBIDDEN_HCI_OPCODES:
                LOG.error(
                    "Prohibited extended HCI command opcode=0x%04x; closing transport",
                    opcode,
                )
                self.close()
                raise RuntimeError(
                    f"Extended advertising/scanning opcode=0x{opcode:04x} prohibited"
                )
        self.queue.append(bytes(packet))
        self.flush()

    def flush(self) -> None:
        while self.queue:
            try:
                written = self.socket.send(self.queue[0])
            except BlockingIOError:
                self.loop.add_writer(self.socket.fileno(), self.flush)
                return
            except OSError:
                self.close()
                raise ConnectionError("HCI socket write failed") from None
            if written != len(self.queue[0]):
                self.close()
                raise ConnectionError("Incomplete HCI packet write")
            packet = self.queue[0]
            if len(packet) >= 4 and packet[0] == 1:
                self.command_opcodes.add(int.from_bytes(packet[1:3], "little"))
            self.queue.popleft()
        self.loop.remove_writer(self.socket.fileno())

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.loop.remove_reader(self.socket.fileno())
            self.loop.remove_writer(self.socket.fileno())
        finally:
            self.socket.close()
            self.on_transport_lost()


def make_device_config(address: str, name: str, advertising_data: bytes) -> DeviceConfiguration:
    config = DeviceConfiguration()
    config.name = name
    config.address = hci.Address(address, hci.Address.RANDOM_DEVICE_ADDRESS)
    config.classic_enabled = False
    config.classic_smp_enabled = False
    config.le_privacy_enabled = False  # Identity is static random, never public.
    config.gap_service_enabled = False
    config.gatt_service_enabled = False
    config.advertising_data = advertising_data
    config.scan_response_data = b""
    config.advertising_interval_min = 100
    config.advertising_interval_max = 150
    return config
