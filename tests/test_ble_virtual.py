"""Real Bumble SMP/GATT exchange between two software controllers.

No Linux radio or BlueZ socket is touched.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import time

import pytest
from bumble import gatt, hci, pairing, smp
from bumble.controller import Controller
from bumble.keys import MemoryKeyStore
from bumble.link import LocalLink

from omniremote.transports.ble.application import Application, advertising_data
from omniremote.transports.ble.hci_linux import LegacyDevice, LegacyHost, make_device_config
from omniremote.transports.ble.peripheral import BleHidPeripheral
from omniremote.transports.ble.security import SecureManager


async def make_radios(tmp_path):
    link = LocalLink()
    devices = []
    for index, address in enumerate(("C1:22:33:44:55:66", "C2:22:33:44:55:77")):
        controller = Controller(
            f"virtual-{index}",
            link=link,
            public_address=hci.Address(f"00:00:00:00:00:0{index}"),
        )
        host = LegacyHost(
            controller_source=controller,
            controller_sink=SimpleNamespace(on_packet=controller.on_packet),
        )
        device = LegacyDevice(
            config=make_device_config(
                address, "OmniRemote", advertising_data("OmniRemote")
            ),
            host=host,
        )
        device.keystore = MemoryKeyStore()
        devices.append(device)
    peripheral, central = devices
    daemon = BleHidPeripheral(
        state_dir=tmp_path, peers=[str(central.random_address)]
    )
    daemon.device = peripheral
    daemon.bonds = peripheral.keystore
    daemon.app = Application(peripheral, daemon, "OmniRemote")
    peripheral.smp_manager = SecureManager(peripheral, daemon)
    peripheral.on(peripheral.EVENT_CONNECTION, daemon.on_connection)
    central.pairing_config_factory = lambda _: pairing.PairingConfig(
        sc=True,
        mitm=False,
        bonding=True,
        identity_address_type=pairing.PairingConfig.AddressType.RANDOM,
    )
    await asyncio.gather(*(device.power_on() for device in devices))
    await peripheral.start_advertising(auto_restart=True)
    connection = await asyncio.wait_for(
        central.connect(peripheral.random_address), 3
    )
    return daemon, peripheral, central, connection


async def teardown(daemon, peripheral, central, connection):
    if central.connections:
        await asyncio.wait_for(connection.disconnect(), 3)
    await peripheral.stop_advertising()
    await asyncio.sleep(0)
    daemon.stopping.set()


async def test_closed_pairing_window_rejects_real_smp_request(tmp_path):
    daemon, peripheral, central, connection = await make_radios(tmp_path)
    try:
        with pytest.raises(Exception):
            await asyncio.wait_for(connection.pair(), 3)
        assert daemon.authorized is False
        assert await peripheral.keystore.get_all() == []
    finally:
        await teardown(daemon, peripheral, central, connection)


async def test_secure_pairing_sets_encryption_and_low_gatt(tmp_path):
    daemon, peripheral, central, connection = await make_radios(tmp_path)
    responses = []
    original_send = peripheral.smp_manager.send_command

    def send(connection, command):
        if isinstance(command, smp.SMP_Pairing_Response_Command):
            responses.append(bytes(command))
        original_send(connection, command)

    peripheral.smp_manager.send_command = send
    try:
        daemon.pair_deadline = time.monotonic() + 30
        await asyncio.wait_for(connection.pair(), 5)
        await asyncio.sleep(0.05)
        assert daemon.authorized is True
        assert daemon.connection.is_encrypted is True
        assert daemon.pairing_open() is False
        assert len(responses) == 1
        response = smp.SMP_Command.from_bytes(responses[0])
        assert int(response.auth_req) == int(smp.AuthReq.SC | smp.AuthReq.BONDING)
        assert not response.initiator_key_distribution & smp.KeyDistribution.LINK_KEY
        assert not response.responder_key_distribution & smp.KeyDistribution.LINK_KEY
        assert response.io_capability == smp.IoCapability.NO_INPUT_NO_OUTPUT
        assert await connection.gatt_client.read_value(
            daemon.app.reports[1].handle
        ) == b"\0\0"
    finally:
        await teardown(daemon, peripheral, central, connection)


async def test_bonded_reconnect_restores_cccd_without_pairing(tmp_path):
    daemon, peripheral, central, connection = await make_radios(tmp_path)
    responses = []
    original_send = peripheral.smp_manager.send_command

    def send(connection, command):
        if isinstance(command, smp.SMP_Pairing_Response_Command):
            responses.append(bytes(command))
        original_send(connection, command)

    peripheral.smp_manager.send_command = send
    try:
        daemon.pair_deadline = time.monotonic() + 30
        await asyncio.wait_for(connection.pair(), 5)
        await asyncio.sleep(0.05)
        report = daemon.app.reports[1]
        descriptor = report.get_descriptor(
            gatt.GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR
        )
        await connection.gatt_client.write_value(
            descriptor.handle, b"\x01\0", with_response=True
        )
        assert daemon.cccd(1) == "0100"
        await connection.disconnect()
        await asyncio.sleep(0.05)
        assert peripheral.is_advertising is True
        connection = await asyncio.wait_for(
            central.connect(peripheral.random_address), 3
        )
        assert daemon.cccd(1) == "0000"
        assert daemon.authorized is False
        await asyncio.wait_for(connection.encrypt(), 3)
        await asyncio.sleep(0.05)
        assert daemon.authorized is True
        assert daemon.cccd(1) == "0100"
        assert len(responses) == 1
    finally:
        await teardown(daemon, peripheral, central, connection)
