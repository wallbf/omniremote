import pytest

from omniremote.errors import UnknownKey, ValidationError
from omniremote.keys import (
    HID_KEY_CODES,
    STANDARD_KEYS,
    normalize_key,
    reports_for,
    validate_delay_ms,
    validate_hold_ms,
    validate_repeats,
)


def test_standard_key_set_is_exact():
    assert STANDARD_KEYS == (
        "up", "down", "left", "right", "ok", "home", "back", "menu",
        "volume_up", "volume_down", "mute", "play_pause", "power",
    )
    assert set(STANDARD_KEYS) <= set(HID_KEY_CODES)


@pytest.mark.parametrize(
    ("alias", "canonical"),
    [
        ("volup", "volume_up"),
        ("vol_up", "volume_up"),
        ("voldown", "volume_down"),
        ("playpause", "play_pause"),
        ("enter", "ok"),
        ("select", "ok"),
        ("VOLUP", "volume_up"),
        (" ok ", "ok"),
    ],
)
def test_aliases_resolve(alias, canonical):
    assert normalize_key(alias) == canonical


def test_unknown_key_is_rejected():
    with pytest.raises(UnknownKey):
        normalize_key("teleport")
    with pytest.raises(UnknownKey):
        normalize_key(True)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("power", (1, b"\x30\0", b"\0\0")),
        ("ok", (1, b"\x41\0", b"\0\0")),
        ("up", (1, b"\x42\0", b"\0\0")),
        ("down", (1, b"\x43\0", b"\0\0")),
        ("left", (1, b"\x44\0", b"\0\0")),
        ("right", (1, b"\x45\0", b"\0\0")),
        ("playpause", (1, b"\xcd\0", b"\0\0")),
        ("wakeup", (2, b"\x83\0", b"\0\0")),
        ("sleep", (2, b"\x82\0", b"\0\0")),
    ],
)
def test_report_encoding_matches_verified_hardware(key, expected):
    assert reports_for(key) == expected


@pytest.mark.parametrize("value", [80, 100, 3000])
def test_hold_bounds_accept(value):
    assert validate_hold_ms(value) == value


@pytest.mark.parametrize("value", [79, 3001, 0, -1, 80.0, True, "80", None])
def test_hold_bounds_reject(value):
    with pytest.raises(ValidationError):
        validate_hold_ms(value)


def test_repeat_and_delay_bounds():
    assert validate_repeats(1) == 1
    assert validate_repeats(20) == 20
    for value in (0, 21, True, 1.0, "2"):
        with pytest.raises(ValidationError):
            validate_repeats(value)
    assert validate_delay_ms(0) == 0
    assert validate_delay_ms(10_000) == 10_000
    for value in (-1, 10_001, True, 1.0):
        with pytest.raises(ValidationError):
            validate_delay_ms(value)
