"""Canonical key names, HID usages and backwards-compatible aliases."""

from __future__ import annotations

import struct

from .errors import UnknownKey, ValidationError

# (HID report id, HID usage). These values are hardware-verified against the
# existing living-room TV and MUST NOT be renumbered.
HID_KEY_CODES: dict[str, tuple[int, int]] = {
    "power": (1, 0x30),
    "menu": (1, 0x40),
    "home": (1, 0x223),
    "back": (1, 0x224),
    "volume_up": (1, 0xE9),
    "volume_down": (1, 0xEA),
    "mute": (1, 0xE2),
    "ok": (1, 0x41),
    "up": (1, 0x42),
    "down": (1, 0x43),
    "left": (1, 0x44),
    "right": (1, 0x45),
    "play_pause": (1, 0xCD),
    # Consumer-control keys retained from the verified implementation.
    "wakeup": (2, 0x83),
    "sleep": (2, 0x82),
}

STANDARD_KEYS: tuple[str, ...] = (
    "up",
    "down",
    "left",
    "right",
    "ok",
    "home",
    "back",
    "menu",
    "volume_up",
    "volume_down",
    "mute",
    "play_pause",
    "power",
)

ALIASES: dict[str, str] = {
    "volup": "volume_up",
    "vol_up": "volume_up",
    "volumeup": "volume_up",
    "voldown": "volume_down",
    "vol_down": "volume_down",
    "volumedown": "volume_down",
    "playpause": "play_pause",
    "play": "play_pause",
    "enter": "ok",
    "select": "ok",
}

MIN_HOLD_MS = 80
MAX_HOLD_MS = 3000
MAX_REPEATS = 20
MAX_DELAY_MS = 10_000
MAX_KEYS_PER_REQUEST = 20


def normalize_key(key: str) -> str:
    """Return the canonical key name or raise :class:`UnknownKey`."""
    if not isinstance(key, str):
        raise UnknownKey("Key names must be strings")
    candidate = key.strip().lower()
    candidate = ALIASES.get(candidate, candidate)
    if candidate not in HID_KEY_CODES:
        raise UnknownKey(f"Unknown key: {key!r}")
    return candidate


def reports_for(key: str) -> tuple[int, bytes, bytes]:
    """Return ``(report_id, key_down_payload, key_up_payload)``."""
    canonical = normalize_key(key)
    report_id, usage = HID_KEY_CODES[canonical]
    return report_id, struct.pack("<H", usage), b"\0\0"


def validate_hold_ms(value: object) -> int:
    if type(value) is not int or not MIN_HOLD_MS <= value <= MAX_HOLD_MS:
        raise ValidationError(f"hold_ms must be an integer from {MIN_HOLD_MS} to {MAX_HOLD_MS}")
    return value


def validate_repeats(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_REPEATS:
        raise ValidationError(f"repeats must be an integer from 1 to {MAX_REPEATS}")
    return value


def validate_delay_ms(value: object) -> int:
    if type(value) is not int or not 0 <= value <= MAX_DELAY_MS:
        raise ValidationError(f"delay_ms must be an integer from 0 to {MAX_DELAY_MS}")
    return value
