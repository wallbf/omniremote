import asyncio
import contextlib
from collections import deque
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bumble import att, hci, pairing, smp
from bumble.device import Device
from bumble.host import Host
from bumble.keys import MemoryKeyStore, PairingKeys

from omniremote.errors import ValidationError
from omniremote.keys import HID_KEY_CODES, reports_for
from omniremote.transports.ble import application, hci_linux, peripheral, security
from omniremote.transports.ble.application import (
    REPORT_MAP,
    Application,
    advertising_data,
)
from omniremote.transports.ble.hci_linux import (
    FORBIDDEN_HCI_OPCODES,
    LegacyDevice,
    LegacyHost,
    Management,
    UserChannel,
    force_device_down,
    make_device_config,
    restore_controller,
)
from omniremote.transports.ble.peripheral import BleHidPeripheral
from omniremote.transports.ble.security import (
    SecureKeyStore,
    SecureManager,
    SecureSession,
    WindowDelegate,
    local_irk,
    mac,
    persistent_identity,
)

PEER = "C2:11:22:33:44:55"
ADDRESS = "C1:22:33:44:55:66"


def device_config(address=ADDRESS, name="OmniRemote"):
    return make_device_config(address, name, advertising_data(name))


def new_device(address=ADDRESS):
    return LegacyDevice(config=device_config(address))


class Connection:
    EVENT_CONNECTION_ENCRYPTION_CHANGE = "encryption_change"
    EVENT_DISCONNECTION = "disconnection"

    def __init__(self, address=PEER, encrypted=True):
        self.peer_address = hci.Address(address, hci.Address.PUBLIC_DEVICE_ADDRESS)
        self.is_encrypted = encrypted
        self.encryption = int(encrypted)
        self.authenticated = True
        self.handle = 1
        self.disconnect = AsyncMock()
        self.on = Mock()


class HostStub:
    def __init__(self, directory=None):
        self.suspended = False
        self.directory = Path(directory) if directory else None
        self.persisted = 0

    def persist_subscriptions(self, connection):
        self.persisted += 1


@pytest.fixture
def temp_dir():
    with tempfile.TemporaryDirectory() as name:
        yield Path(name)


def make_peripheral(temp_dir, peers=(PEER,)):
    return BleHidPeripheral(state_dir=temp_dir, peers=list(peers))


def attach_device(p, encrypted=True):
    p.device = new_device()
    p.app = Application(p.device, p, "OmniRemote")
    p.connection = Connection(encrypted=encrypted)
    p.authorized = True
    return p.connection


def enable_reports(p):
    for report in p.app.reports.values():
        p.device.gatt_server.write_cccd(p.connection, report, b"\x01\0")


# --------------------------------------------------------------------- GATT/app
async def test_gatt_database_low_handles_services_and_report_references():
    device = new_device()
    app = Application(device, HostStub())
    handles = [attribute.handle for attribute in device.gatt_server.attributes]
    assert handles == list(range(1, len(handles) + 1))
    assert max(handles) < 0x40
    assert [bytes(service.uuid) for service in device.gatt_server.services] == [
        bytes.fromhex(value) for value in ("0018", "0118", "0a18", "0f18", "1218")
    ]
    for report_id, report in app.reports.items():
        assert report.get_descriptor(
            application.gatt.GATT_REPORT_REFERENCE_DESCRIPTOR
        ).value == bytes([report_id, 1])
        assert report.get_descriptor(
            application.gatt.GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR
        ) is not None


async def test_report_map_and_all_keys_are_preserved():
    expected = bytes.fromhex(
        "05 0c 09 01 a1 01 85 01 15 00 26 24 02 75 10 95 01 "
        "19 00 2a 24 02 81 00 c0 "
        "05 01 09 80 a1 01 85 02 16 81 00 26 83 00 75 10 95 01 "
        "19 81 29 83 81 40 c0"
    )
    assert REPORT_MAP == expected
    assert HID_KEY_CODES["power"] == (1, 0x30)
    assert HID_KEY_CODES["play_pause"] == (1, 0xCD)
    for key in HID_KEY_CODES:
        report_id, down, up = reports_for(key)
        assert len(down) == 2 and up == b"\0\0"


def test_advertising_is_le_only_flags_06_and_fits():
    data = advertising_data("OmniRemote")
    assert data[:3] == b"\x02\x01\x06"
    assert bytes.fromhex("031218") in data
    assert b"\x09OmniRemote" in data
    assert len(data) <= 31
    with pytest.raises(ValueError):
        advertising_data("x" * 30)


def test_device_config_is_classic_free_and_static():
    device = new_device()
    assert device.config.classic_enabled is False
    assert device.config.classic_smp_enabled is False
    assert device.config.le_privacy_enabled is False
    assert device.random_address.is_static


async def test_security_permissions_and_cccd_values():
    device = new_device()
    host = HostStub()
    app = Application(device, host)
    connection = Connection(encrypted=False)
    attributes = {
        row["name"]: device.gatt_server.get_attribute(int(row["handle"], 16))
        for row in app.handles
        if row["name"] != "characteristic_declaration"
    }
    assert attributes["HID.information"].value == b"\x11\x01\0\x02"
    assert attributes["Battery.level"].value == b"\x64"
    for name in (
        "HID.report_map",
        "HID.report1",
        "HID.report2",
        "HID.report1.cccd",
        "HID.report2.cccd",
    ):
        with pytest.raises(att.ATT_Error) as error:
            await attributes[name].read_value(connection)
        assert error.value.error_code == att.ATT_INSUFFICIENT_ENCRYPTION_ERROR
    for name in (
        "HID.report1.cccd",
        "HID.report2.cccd",
        "HID.protocol_mode",
        "HID.control_point",
    ):
        with pytest.raises(att.ATT_Error) as error:
            await attributes[name].write_value(connection, b"\x01\0")
        assert error.value.error_code == att.ATT_INSUFFICIENT_ENCRYPTION_ERROR

    for value in (b"\x02\0", b"\x03\0", b"\x01", b"\x01\0\0"):
        with pytest.raises(att.ATT_Error):
            await attributes["HID.report1.cccd"].write_value(
                Connection(encrypted=True), value
            )


# ------------------------------------------------------------------- pairing
async def test_pairing_window_delegate_and_key_distribution(temp_dir):
    p = make_peripheral(temp_dir)
    delegate = WindowDelegate(p)
    assert await delegate.accept() is False
    p.pair_deadline = time.monotonic() + 10
    assert await delegate.accept() is True
    assert await delegate.confirm() is True
    assert await delegate.key_distribution_response(0x0F, 0x0F) == (3, 3)
    p.pair_deadline = time.monotonic() - 0.01
    assert await delegate.accept() is False
    assert await delegate.confirm() is False


async def test_secure_session_rejects_legacy_or_short_key_requests():
    session = object.__new__(SecureSession)
    session.send_pairing_failed = Mock()
    for auth_req, size in (
        (smp.AuthReq.BONDING, 16),
        (smp.AuthReq.SC, 16),
        (smp.AuthReq.SC | smp.AuthReq.BONDING, 15),
    ):
        session.send_pairing_failed.reset_mock()
        await session.on_smp_pairing_request_command_async(
            SimpleNamespace(auth_req=auth_req, maximum_encryption_key_size=size)
        )
        session.send_pairing_failed.assert_called_once_with(
            smp.ErrorCode.AUTHENTICATION_REQUIREMENTS
        )
    with patch.object(smp.Session, "on_smp_pairing_request_command_async",
                      new=AsyncMock()) as original:
        await session.on_smp_pairing_request_command_async(
            SimpleNamespace(
                auth_req=smp.AuthReq.SC | smp.AuthReq.BONDING,
                maximum_encryption_key_size=16,
            )
        )
    original.assert_awaited_once()


async def test_pairing_rejects_wrong_identity_before_storage(temp_dir):
    p = make_peripheral(temp_dir)
    p.device = new_device()
    p.bonds = SecureKeyStore("test", str(temp_dir / "keys.json"))
    p.connection = Connection()
    manager = SecureManager(p.device, p)
    bad = hci.Address("00:11:22:33:44:55", hci.Address.PUBLIC_DEVICE_ADDRESS)
    keys = PairingKeys()
    await p.bonds.update(str(bad), keys)
    await manager.on_pairing(
        SimpleNamespace(connection=p.connection, sc=True, bonding=True), bad, keys
    )
    assert await p.bonds.get(str(bad)) is None
    p.connection.disconnect.assert_awaited_once()
    assert p.authorized is False


async def test_pairing_accepts_expected_identity_and_saves_private_json(temp_dir):
    p = make_peripheral(temp_dir)
    attach_device(p)
    p.bonds = SecureKeyStore("test", str(temp_dir / "keys.json"))
    p.device.keystore = p.bonds
    p.device.on_pairing = Mock()
    p.pair_deadline = time.monotonic() + 10
    manager = SecureManager(p.device, p)
    keys = PairingKeys()
    await manager.on_pairing(
        SimpleNamespace(connection=p.connection, sc=True, bonding=True),
        p.connection.peer_address,
        keys,
    )
    assert p.authorized is True
    assert p.pairing_open() is False
    assert await p.bonds.get(str(p.connection.peer_address)) is not None
    if os.name == "posix":
        assert stat.S_IMODE(Path(p.bonds.filename).stat().st_mode) == 0o600


async def test_legacy_or_nonbonding_pairing_cannot_be_committed(temp_dir):
    p = make_peripheral(temp_dir)
    p.device = new_device()
    p.bonds = SecureKeyStore("test", str(temp_dir / "keys.json"))
    p.connection = Connection()
    manager = SecureManager(p.device, p)
    for sc, bonding in ((False, True), (True, False)):
        await manager.on_pairing(
            SimpleNamespace(connection=p.connection, sc=sc, bonding=bonding),
            p.connection.peer_address,
            PairingKeys(),
        )
    assert await p.bonds.get(str(p.connection.peer_address)) is None
    assert p.connection.disconnect.await_count == 2


# ---------------------------------------------------------------------- press
async def test_press_gates(temp_dir):
    for state, message in (
        ("disconnected", "Not connected"),
        ("plaintext", "not encrypted"),
        ("unverified", "bond"),
        ("unsubscribed", "CCCD"),
        ("suspended", "suspended"),
    ):
        p = make_peripheral(temp_dir)
        attach_device(p)
        p.device.gatt_server.subscribers.clear()
        if state == "disconnected":
            p.connection = None
        elif state == "plaintext":
            p.connection.is_encrypted = False
        elif state == "unverified":
            p.authorized = False
        elif state == "suspended":
            p.suspended = True
        with pytest.raises(RuntimeError, match=message):
            await p.press("wakeup")


async def test_every_key_sends_down_then_release():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        p.device.gatt_server.notify_subscriber = AsyncMock()
        for key in HID_KEY_CODES:
            p.device.gatt_server.notify_subscriber.reset_mock()
            result = await p.press(key)
            assert result["ok"] is True
            report_id, down, up = reports_for(key)
            calls = p.device.gatt_server.notify_subscriber.await_args_list
            assert [call.args[2] for call in calls] == [down, up]
            assert calls[0].args[1] is p.app.reports[report_id]


async def test_release_attempted_after_notification_failure():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        report = p.app.reports[2]
        p.device.gatt_server.write_cccd(p.connection, report, b"\x01\0")
        p.device.gatt_server.notify_subscriber = AsyncMock(
            side_effect=[RuntimeError("send failed"), None]
        )
        with pytest.raises(RuntimeError, match="send failed"):
            await p.press("wakeup")
        assert p.device.gatt_server.notify_subscriber.await_count == 2
        assert report.value == b"\0\0"


async def test_hold_timing_and_no_generated_repeat():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        events = []

        async def notify(connection, report, value, force=False):
            events.append((value, time.monotonic()))

        p.device.gatt_server.notify_subscriber = notify
        await p.press("up", 120)
        assert [value for value, _ in events] == [b"\x42\0", b"\0\0"]
        assert 0.115 <= events[1][1] - events[0][1] < 0.5


async def test_invalid_hold_rejected_before_notification():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        p.device.gatt_server.notify_subscriber = AsyncMock()
        for value in (79, 3001, 0, -1, 80.0, True, "1500", None):
            with pytest.raises(ValidationError):
                await p.press("up", value)
        p.device.gatt_server.notify_subscriber.assert_not_awaited()


async def test_cancel_during_hold_releases():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        down = asyncio.Event()

        async def notify(connection, report, value, force=False):
            if value != b"\0\0":
                down.set()

        p.device.gatt_server.notify_subscriber = AsyncMock(side_effect=notify)
        task = asyncio.create_task(p.press("up", 3000))
        await down.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [
            call.args[2]
            for call in p.device.gatt_server.notify_subscriber.await_args_list
        ] == [b"\x42\0", b"\0\0"]


async def test_cancel_during_release_keeps_lock():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        releasing, finish = asyncio.Event(), asyncio.Event()
        events = []

        async def notify(connection, report, value, force=False):
            events.append(value)
            if value == b"\0\0" and len(events) == 2:
                releasing.set()
                await finish.wait()

        p.device.gatt_server.notify_subscriber = notify
        first = asyncio.create_task(p.press("up"))
        await releasing.wait()
        second = asyncio.create_task(p.press("down"))
        first.cancel()
        await asyncio.sleep(0.02)
        assert events == [b"\x42\0", b"\0\0"]
        assert p.press_lock.locked()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert events == [b"\x42\0", b"\0\0", b"\x43\0", b"\0\0"]


async def test_shutdown_releases_hold_and_rejects_queued_press():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        down = asyncio.Event()
        p.device.gatt_server.notify_subscriber = AsyncMock(
            side_effect=lambda *a, **k: down.set()
        )
        first = asyncio.create_task(p.press("up", 3000))
        await down.wait()
        second = asyncio.create_task(p.press("down"))
        p.stopping.set()
        await asyncio.wait_for(first, 0.5)
        with pytest.raises(RuntimeError, match="stopping"):
            await second
        assert p.app.reports[1].value == b"\0\0"


async def test_suspend_after_down_does_not_block_release():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)

        async def notify(connection, report, value, force=False):
            p.suspended = True

        p.device.gatt_server.notify_subscriber = AsyncMock(side_effect=notify)
        await p.press("up")
        assert p.device.gatt_server.notify_subscriber.await_count == 2


async def test_press_rejects_wrong_active_peer():
    with tempfile.TemporaryDirectory() as name:
        p = make_peripheral(Path(name))
        attach_device(p)
        enable_reports(p)
        p.device.gatt_server.notify_subscriber = AsyncMock()
        with pytest.raises(RuntimeError, match="different peer"):
            await p.press("up", expected_peer="11:22:33:44:55:66")
        p.device.gatt_server.notify_subscriber.assert_not_awaited()


# -------------------------------------------------------------- CCCD/subscriptions
async def test_subscriptions_persist_only_for_encrypted_verified_bond(temp_dir):
    p = make_peripheral(temp_dir)
    attach_device(p)
    p.device.gatt_server.write_cccd(p.connection, p.app.reports[1], b"\x01\0")
    path = temp_dir / "bumble-cccd.json"
    p.authorized = False
    p.persist_subscriptions(p.connection)
    assert not path.exists()
    p.authorized = True
    p.connection.is_encrypted = False
    p.persist_subscriptions(p.connection)
    assert not path.exists()
    p.connection.is_encrypted = True
    p.persist_subscriptions(p.connection)
    assert path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    p.device.gatt_server.subscribers.clear()
    p.authorized = False
    p.restore_subscriptions(p.connection)
    assert p.cccd(1) == "0000"
    p.authorized = True
    p.restore_subscriptions(p.connection)
    assert p.cccd(1) == "0100"
    assert p.cccd(2) == "0000"


async def test_current_cccd_disable_wins_over_persisted_enable(temp_dir):
    p = make_peripheral(temp_dir)
    attach_device(p)
    report = p.app.reports[1]
    p.subscriptions[str(p.connection.peer_address)] = {str(report.handle): "0100"}
    p.device.gatt_server.write_cccd(p.connection, report, b"\0\0")
    p.restore_subscriptions(p.connection)
    assert p.cccd(1) == "0000"


# ------------------------------------------------------------------ identity/files
async def test_identity_is_persistent_static_and_files_are_private(temp_dir):
    first = persistent_identity(temp_dir)
    assert first == persistent_identity(temp_dir)
    assert hci.Address(first).is_static
    assert local_irk(temp_dir) == local_irk(temp_dir)
    assert len(local_irk(temp_dir)) == 16
    if os.name == "posix":
        assert stat.S_IMODE((temp_dir / "static-addr").stat().st_mode) == 0o600
        assert stat.S_IMODE((temp_dir / "bumble-irk.bin").stat().st_mode) == 0o600


async def test_invalid_identity_is_never_replaced(temp_dir):
    path = temp_dir / "static-addr"
    path.write_text("00:11:22:33:44:55\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="random static"):
        persistent_identity(temp_dir)
    assert path.read_text() == "00:11:22:33:44:55\n"


def test_mac_validation():
    assert mac("aa:bb:cc:dd:ee:ff/P") == "AA:BB:CC:DD:EE:FF"
    with pytest.raises(ValueError):
        mac("nope")


# --------------------------------------------------------------- HCI safeguards
async def test_legacy_host_hides_and_blocks_extended_commands():
    host = LegacyHost()
    with patch.object(Host, "supports_command", return_value=True):
        assert host.supports_command(0x2006) is True
        for opcode in FORBIDDEN_HCI_OPCODES:
            assert host.supports_command(opcode) is False
    with patch.object(Host, "_send_command", new_callable=AsyncMock) as send:
        with pytest.raises(RuntimeError, match="prohibited"):
            await host._send_command(
                hci.HCI_LE_Set_Extended_Advertising_Enable_Command(
                    enable=0,
                    advertising_handles=[],
                    durations=[],
                    max_extended_advertising_events=[],
                )
            )
    send.assert_not_awaited()


async def test_hci_timeout_stops_safely_and_permanently():
    p = make_peripheral(Path(tempfile.mkdtemp()))
    p.transport = Mock()
    host = LegacyHost(on_timeout=p.on_hci_timeout)

    async def hang(*args):
        await asyncio.Event().wait()

    with patch.object(hci_linux, "HCI_COMMAND_TIMEOUT", 0.02), patch.object(
        Host, "_send_command", side_effect=hang
    ):
        with pytest.raises(RuntimeError, match="timeout opcode=0x200a"):
            await host.send_sync_command(
                hci.HCI_LE_Set_Advertising_Enable_Command(advertising_enable=1)
            )
    assert p.stopping.is_set()
    assert "0x200a" in p.failure
    p.transport.close.assert_called_once()
    with pytest.raises(RuntimeError, match="stopped after command timeout"):
        await host.send_sync_command(hci.HCI_Reset_Command())


async def test_transport_guard_blocks_extended_commands_before_socket_send():
    channel = UserChannel.__new__(UserChannel)
    channel.closed = False
    channel.queue = deque()
    channel.socket = Mock()
    channel.close = Mock()
    for opcode in (0x2039, 0x2036, 0x2041):
        with pytest.raises(RuntimeError, match="prohibited"):
            channel.on_packet(b"\x01" + opcode.to_bytes(2, "little") + b"\0")
    channel.socket.send.assert_not_called()
    assert list(channel.queue) == []


def test_management_status_error_has_no_packet_contents():
    mgmt = Management.__new__(Management)
    mgmt.sock = Mock()
    mgmt.sock.recv.return_value = struct.pack("<HHHHB", 2, 0, 3, 5, 5)
    with pytest.raises(RuntimeError, match="^mgmt opcode=0x0005 status=0x05$"):
        mgmt.command(5, b"\0")
    mgmt.sock.sendall.assert_called_once_with(struct.pack("<HHH", 5, 0, 1) + b"\0")


def test_management_command_uses_instance_controller_index():
    mgmt = Management.__new__(Management)
    mgmt.index = 3
    mgmt.sock = Mock()
    mgmt.sock.recv.return_value = (
        struct.pack("<HHH", 1, 3, 3) + struct.pack("<HB", 5, 0)
    )
    assert mgmt.command(5, b"\0") == b""
    mgmt.sock.sendall.assert_called_once_with(struct.pack("<HHH", 5, 3, 1) + b"\0")


async def test_release_restores_original_controller_policy():
    mgmt = Mock()
    mgmt.info.return_value = {
        "powered": True,
        "bredr": True,
        "privacy": False,
        "address": "11:22:33:44:55:66",
    }
    with patch.object(hci_linux, "Management", return_value=mgmt), patch.object(
        hci_linux, "wait_for_bluez", new_callable=AsyncMock
    ) as wait:
        wait.return_value = {"bluez_returned": True}
        result = await restore_controller(release=True)
    assert result["bluez_returned"] is True
    assert [call.args for call in mgmt.command.call_args_list] == [
        (5, b"\0"),
        (0x2B, bytes(6)),
        (0x2F, bytes(17)),
        (0x2A, b"\x01"),
        (5, b"\x01"),
    ]
    mgmt.close.assert_called_once()


async def test_release_failure_still_powers_controller_on():
    mgmt = Mock()
    mgmt.command.side_effect = [None, RuntimeError("static failed"), None]
    with patch.object(hci_linux, "Management", return_value=mgmt):
        with pytest.raises(RuntimeError, match="static failed"):
            await restore_controller(release=True)
    assert mgmt.command.call_args_list[-1].args == (5, b"\x01")
    mgmt.close.assert_called_once()


async def test_restore_controller_uses_selected_index():
    mgmt = Mock()
    mgmt.info.return_value = {
        "powered": True,
        "bredr": True,
        "privacy": False,
        "address": "11:22:33:44:55:66",
    }
    with patch.object(hci_linux, "Management", return_value=mgmt) as manager, patch.object(
        hci_linux, "wait_for_bluez", new_callable=AsyncMock
    ) as wait:
        wait.return_value = {"bluez_returned": True}
        await restore_controller({"powered": True}, index=2)
    manager.assert_called_once_with(2)
    wait.assert_awaited_once_with(
        expected_address="11:22:33:44:55:66", index=2
    )


async def test_user_channel_bind_failure_closes_socket():
    sock = Mock()
    sock.bind.side_effect = OSError("busy")
    with patch.object(hci_linux.socket, "socket", return_value=sock):
        with pytest.raises(OSError):
            UserChannel(2)
    sock.bind.assert_called_once_with((2, hci_linux.HCI_CHANNEL_USER))
    sock.close.assert_called_once()


@pytest.mark.parametrize("index", [0, 2])
def test_ioctl_fallback_uses_authorized_index(index):
    sock = Mock()
    sock.fileno.return_value = 73
    context = Mock()
    context.__enter__ = Mock(return_value=sock)
    context.__exit__ = Mock(return_value=False)
    fake_fcntl = SimpleNamespace(ioctl=Mock())
    with patch.object(hci_linux.socket, "socket", return_value=context), patch.dict(
        "sys.modules", {"fcntl": fake_fcntl}
    ):
        force_device_down(index)
    ioctl = fake_fcntl.ioctl
    ioctl.assert_called_once_with(73, 0x400448CA, index)


def test_peripheral_reports_selected_adapter(temp_dir):
    p = BleHidPeripheral(state_dir=temp_dir, peers=[PEER], adapter="hci2")
    assert p.adapter_index == 2
    assert p.status()["transport"] == "hci-socket:2"
    assert p.health()["adapter"] == "hci2"


@pytest.mark.parametrize(("name", "expected"), [("hci0", 0), ("hci3", 3)])
def test_adapter_index_parsing(name, expected):
    assert hci_linux.adapter_index(name) == expected


def test_adapter_index_rejects_unknown_names():
    for name in ("hci", "hciX", "ttyUSB0", ""):
        with pytest.raises(ValueError, match="adapter name"):
            hci_linux.adapter_index(name)


# --------------------------------------------------------------- takeover/restore
async def test_setup_propagates_selected_adapter_index(temp_dir):
    p = BleHidPeripheral(state_dir=temp_dir, peers=[PEER], adapter="hci2")
    mgmt = Mock()
    mgmt.info.return_value = {"powered": True}
    with patch.object(peripheral, "Management", return_value=mgmt) as manager, patch.object(
        peripheral, "force_device_down"
    ) as down, patch.object(
        peripheral, "UserChannel", side_effect=RuntimeError("bind failed")
    ) as channel, patch.object(
        peripheral, "restore_controller", new_callable=AsyncMock
    ) as restore:
        restore.return_value = {"seconds": 0.1}
        with pytest.raises(RuntimeError, match="bind failed"):
            await p.start()
    manager.assert_called_once_with(2)
    down.assert_not_called()
    channel.assert_called_once_with(2)
    restore.assert_awaited_once_with({"powered": True}, index=2)


async def test_takeover_failure_still_restores_controller(temp_dir):
    p = make_peripheral(temp_dir)
    mgmt = Mock()
    mgmt.info.return_value = {"powered": True}
    with patch.object(peripheral, "Management", return_value=mgmt), patch.object(
        peripheral, "UserChannel", side_effect=RuntimeError("bind failed")
    ), patch.object(peripheral, "force_device_down") as down, patch.object(
        peripheral, "restore_controller", new_callable=AsyncMock
    ) as restore:
        restore.return_value = {"seconds": 0.2}
        with pytest.raises(RuntimeError, match="bind failed"):
            await p.start()
    mgmt.command.assert_called_once_with(0x0005, b"\0")
    down.assert_not_called()
    restore.assert_awaited_once_with({"powered": True}, index=0)
    assert json.loads((temp_dir / "bumble-stop-result.json").read_text())["ok"] is True


async def test_mgmt_and_ioctl_failure_never_opens_user_channel(temp_dir):
    p = make_peripheral(temp_dir)
    mgmt = Mock()
    mgmt.info.return_value = {"powered": True}
    mgmt.command.side_effect = RuntimeError("mgmt opcode=0x0005 status=0x05")
    with patch.object(peripheral, "Management", return_value=mgmt), patch.object(
        peripheral, "UserChannel"
    ) as transport, patch.object(
        peripheral, "force_device_down", side_effect=OSError("ioctl failed")
    ) as down, patch.object(
        peripheral, "restore_controller", new_callable=AsyncMock
    ) as restore:
        restore.return_value = {"seconds": 0.025}
        with pytest.raises(OSError, match="ioctl failed"):
            await p.start()
    down.assert_called_once_with(0)
    transport.assert_not_called()
    restore.assert_awaited_once_with({"powered": True}, index=0)
    assert json.loads((temp_dir / "bumble-stop-result.json").read_text())["ok"] is True


async def test_mgmt_failure_falls_back_to_down_ioctl_before_user_channel(temp_dir):
    p = make_peripheral(temp_dir)
    mgmt = Mock()
    mgmt.info.return_value = {"powered": True}
    mgmt.command.side_effect = RuntimeError("mgmt opcode=0x0005 status=0x05")
    order = []

    def down(_index=0):
        order.append("down")

    def bind(_index=0):
        order.append("bind")
        raise RuntimeError("reached user channel")

    with patch.object(peripheral, "Management", return_value=mgmt), patch.object(
        peripheral, "UserChannel", side_effect=bind
    ), patch.object(peripheral, "force_device_down", side_effect=down), patch.object(
        peripheral, "restore_controller", new_callable=AsyncMock
    ) as restore:
        restore.return_value = {"seconds": 0.025}
        with pytest.raises(RuntimeError, match="reached user channel"):
            await p.start()
    assert order == ["down", "bind"]
    assert p.takeover["method"] == "HCIDEVDOWN"
    assert p.takeover["ioctl_fallback_used"] is True
    takeover = json.loads((temp_dir / "bumble-takeover.json").read_text())
    assert takeover["ioctl_fallback_used"] is True
    restore.assert_awaited_once_with({"powered": True}, index=0)


async def test_status_never_contains_key_material(temp_dir):
    p = make_peripheral(temp_dir)
    attach_device(p)
    p.address = ADDRESS
    p.bonds = SecureKeyStore("test", str(temp_dir / "keys.json"))
    status = p.status()
    assert status["connected"] is True
    assert status["encrypted"] is True
    assert status["cccd"] == {"1": "0000", "2": "0000"}
    assert status["handles"] == p.app.handles
    text = json.dumps(status).lower()
    for word in ("ltk", "irk", "link_key"):
        assert word not in text


def test_bind_hci_channel_falls_back_to_libc_on_python311_wrong_format():
    sock = Mock()
    sock.bind.side_effect = OSError("bind(): wrong format")
    sock.fileno.return_value = 17
    fake_libc = Mock()
    fake_libc.bind.return_value = 0
    with patch.object(hci_linux.ctypes, "CDLL", return_value=fake_libc):
        hci_linux.bind_hci_channel(sock, hci_linux.HCI_DEV_NONE, hci_linux.HCI_CHANNEL_CONTROL)
    expected = struct.pack(
        "=HHH", hci_linux.AF_BLUETOOTH, hci_linux.HCI_DEV_NONE, hci_linux.HCI_CHANNEL_CONTROL
    )
    fake_libc.bind.assert_called_once_with(17, expected, 6)

    fake_libc.bind.return_value = -1
    with patch.object(hci_linux.ctypes, "CDLL", return_value=fake_libc), patch.object(
        hci_linux.ctypes, "get_errno", return_value=1
    ):
        with pytest.raises(OSError) as err:
            hci_linux.bind_hci_channel(sock, 0, hci_linux.HCI_CHANNEL_USER)
    assert err.value.errno == 1
