"""HOGP peripheral GATT database, advertising payload and press encoding."""

from __future__ import annotations

import struct

from bumble import att, gatt
from bumble.core import UUID

from ...keys import reports_for

# Deliberately identical to the hardware-verified implementation.  Report IDs
# live in the 0x2908 report-reference descriptor, not in payloads.
REPORT_MAP = bytes.fromhex(
    "05 0c 09 01 a1 01 85 01 15 00 26 24 02 75 10 95 01 "
    "19 00 2a 24 02 81 00 c0 "
    "05 01 09 80 a1 01 85 02 16 81 00 26 83 00 75 10 95 01 "
    "19 81 29 83 81 40 c0"
)


def advertising_data(name: str) -> bytes:
    encoded = name.encode("utf-8")
    payload = (
        bytes.fromhex("02 01 06 03 03 12 18 03 19 80 01")
        + bytes([len(encoded) + 1, 0x09])
        + encoded
    )
    if len(payload) > 31:
        raise ValueError("Advertising data exceeds the 31-byte legacy limit")
    return payload


def reports_for_key(key: str) -> tuple[int, bytes, bytes]:
    return reports_for(key)


class Application:
    """Builds the GAP/GATT/DIS/Battery/HID services on a Bumble device."""

    def __init__(self, device, host: object, device_name: str = "OmniRemote") -> None:
        self.device = device
        self.host = host
        self.device_name = device_name
        self.reports: dict[int, gatt.Characteristic] = {}
        self.labels: dict[int, str] = {}
        self.subscribable: list[gatt.Characteristic] = []
        P, A = gatt.Characteristic.Properties, att.Attribute
        read = A.READABLE
        secure_read = read | A.READ_REQUIRES_ENCRYPTION
        secure_write = A.WRITEABLE | A.WRITE_REQUIRES_ENCRYPTION

        def char(label, uuid, properties, permissions, value):
            result = gatt.Characteristic(UUID.from_16_bits(uuid), properties, permissions, value)
            self.labels[id(result)] = label
            return result

        def cccd(characteristic, label, indication=False):
            def write(bearer, value):
                allowed = (b"\0\0", b"\x02\0" if indication else b"\x01\0")
                if value not in allowed:
                    raise att.ATT_Error(error_code=att.ErrorCode.VALUE_NOT_ALLOWED)
                device.gatt_server.write_cccd(bearer, characteristic, value)
                host.persist_subscriptions(bearer)

            descriptor = gatt.Descriptor(
                gatt.GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR,
                secure_read | secure_write,
                att.AttributeValueV2(
                    read=lambda bearer: device.gatt_server.read_cccd(bearer, characteristic),
                    write=write,
                ),
            )
            characteristic.descriptors = [*characteristic.descriptors, descriptor]
            self.labels[id(descriptor)] = label
            self.subscribable.append(characteristic)

        gap = gatt.Service(
            UUID.from_16_bits(0x1800),
            [
                char("GAP.name", 0x2A00, P.READ, read, device_name.encode("utf-8")),
                char("GAP.appearance", 0x2A01, P.READ, read, b"\x80\x01"),
            ],
        )
        changed = char("GATT.service_changed", 0x2A05, P.INDICATE, read, b"\x01\0\xff\xff")
        cccd(changed, "GATT.service_changed.cccd", indication=True)
        generic = gatt.Service(UUID.from_16_bits(0x1801), [changed])
        dis = gatt.Service(
            UUID.from_16_bits(0x180A),
            [char("DIS.pnp_id", 0x2A50, P.READ, read, b"\x02\0\0\0\0\x00\x01")],
        )
        battery = gatt.Service(
            UUID.from_16_bits(0x180F),
            [char("Battery.level", 0x2A19, P.READ, read, b"\x64")],
        )
        hid_chars = [
            char("HID.information", 0x2A4A, P.READ, read, b"\x11\x01\0\x02"),
            char("HID.report_map", 0x2A4B, P.READ, secure_read, REPORT_MAP),
        ]
        for report_id in (1, 2):
            report = char(
                f"HID.report{report_id}",
                0x2A4D,
                P.READ | P.NOTIFY,
                secure_read,
                b"\0\0",
            )
            cccd(report, f"HID.report{report_id}.cccd")
            reference = gatt.Descriptor(
                gatt.GATT_REPORT_REFERENCE_DESCRIPTOR, read, bytes([report_id, 1])
            )
            self.labels[id(reference)] = f"HID.report{report_id}.reference"
            report.descriptors = [*report.descriptors, reference]
            self.reports[report_id] = report
            hid_chars.append(report)

        def protocol_write(connection, value):
            if value != b"\x01":
                raise att.ATT_Error(error_code=att.ErrorCode.VALUE_NOT_ALLOWED)

        def control_write(connection, value):
            if value not in (b"\0", b"\x01"):
                raise att.ATT_Error(error_code=att.ErrorCode.VALUE_NOT_ALLOWED)
            host.suspended = value == b"\0"

        hid_chars += [
            char(
                "HID.protocol_mode",
                0x2A4E,
                P.READ | P.WRITE_WITHOUT_RESPONSE,
                secure_read | secure_write,
                att.AttributeValue(read=lambda _: b"\x01", write=protocol_write),
            ),
            char(
                "HID.control_point",
                0x2A4C,
                P.WRITE_WITHOUT_RESPONSE,
                secure_write,
                att.AttributeValue(write=control_write),
            ),
        ]
        hid = gatt.Service(UUID.from_16_bits(0x1812), hid_chars)
        for label, service in (
            ("GAP", gap),
            ("GATT", generic),
            ("DIS", dis),
            ("Battery", battery),
            ("HID", hid),
        ):
            self.labels[id(service)] = label
            device.add_service(service)
        self.handles = [
            {
                "handle": f"0x{attribute.handle:04x}",
                "uuid": str(attribute.type),
                "name": self.labels.get(id(attribute), "characteristic_declaration"),
            }
            for attribute in device.gatt_server.attributes
        ]
        if max(attribute.handle for attribute in device.gatt_server.attributes) >= 0x40:
            raise RuntimeError("GATT database exceeds the low-handle budget")
