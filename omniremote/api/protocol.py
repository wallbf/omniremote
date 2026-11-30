"""Request validation and error envelopes for the REST-style JSON API."""

from __future__ import annotations

from typing import Any, Mapping

from ..errors import OmniRemoteError, ValidationError
from ..keys import (
    MAX_KEYS_PER_REQUEST,
    validate_delay_ms,
    validate_hold_ms,
    validate_repeats,
)


def _body(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError("JSON body must be an object")
    return value


def parse_power_body(value: object) -> bool:
    body = _body(value)
    target = body.get("target")
    if target == "on":
        return True
    if target == "off":
        return False
    raise ValidationError('target must be exactly "on" or "off"')


def parse_keys_body(value: object) -> dict[str, Any]:
    body = _body(value)
    keys = body.get("keys")
    if isinstance(keys, str):
        keys = [keys]
    if not isinstance(keys, list) or not keys:
        raise ValidationError("keys must be a non-empty list of key names")
    if len(keys) > MAX_KEYS_PER_REQUEST:
        raise ValidationError(f"At most {MAX_KEYS_PER_REQUEST} keys may be sent per request")
    cleaned = []
    for key in keys:
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            raise ValidationError("Every key must be a non-empty string of at most 64 characters")
        cleaned.append(key.strip())
    return {
        "keys": cleaned,
        "hold_ms": validate_hold_ms(body.get("hold_ms", 80)),
        "repeats": validate_repeats(body.get("repeats", 1)),
        "delay_ms": validate_delay_ms(body.get("delay_ms", 400)),
    }


def parse_pairing_body(value: object) -> int:
    body = _body(value)
    seconds = body.get("seconds", 120)
    if type(seconds) is not int or not 0 <= seconds <= 3600:
        raise ValidationError("seconds must be an integer from 0 to 3600")
    return seconds


def error_payload(error: OmniRemoteError) -> dict[str, Any]:
    return {"ok": False, "error": error.as_dict()}
