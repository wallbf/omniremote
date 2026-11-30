"""Lossless, private migration of the legacy Bumble key directory."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from .errors import ConfigError

LEGACY_NAMES = {
    "keys": "bumble-keys.json",
    "irk": "bumble-irk.bin",
    "cccd": "bumble-cccd.json",
    "static": "static-addr",
}
REQUIRED = ("keys", "static")
MAC_RE = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_private(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ConfigError(f"{path.name} must be a regular file")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            return stream.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _validate(name: str, data: bytes) -> None:
    if name == "irk":
        if len(data) != 16:
            raise ConfigError("bumble-irk.bin must contain exactly 16 bytes")
        return
    if name == "static":
        try:
            text = data.decode("ascii").strip().upper()
        except UnicodeDecodeError:
            raise ConfigError("static-addr must be ASCII") from None
        if not MAC_RE.fullmatch(text):
            raise ConfigError("static-addr is not a colon-separated Bluetooth address")
        bits = int(text.replace(":", ""), 16)
        if bits >> 46 != 3 or bits & ((1 << 46) - 1) in (0, (1 << 46) - 1):
            raise ConfigError("static-addr is not a random static Bluetooth address")
        return
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ConfigError(f"{LEGACY_NAMES[name]} is not valid UTF-8 JSON") from None
    if not isinstance(value, dict):
        raise ConfigError(f"{LEGACY_NAMES[name]} must contain a JSON object")
    if name == "cccd":
        for address, subscriptions in value.items():
            if not isinstance(subscriptions, dict):
                raise ConfigError("bumble-cccd.json entries must be objects")
            for handle, setting in subscriptions.items():
                if not isinstance(handle, str) or not isinstance(setting, str):
                    raise ConfigError("bumble-cccd.json must map handles to hex strings")
                if setting not in ("0000", "0100", "0200"):
                    raise ConfigError("bumble-cccd.json contains an invalid CCCD value")


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    descriptor = os.open(
        temp,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW,
        0o600,
    )
    with os.fdopen(descriptor, "wb") as stream:
        try:
            os.fchmod(stream.fileno(), 0o600)
        except (AttributeError, NotImplementedError, OSError):
            if os.name == "posix":
                raise
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        if os.name == "posix":
            raise


def migrate_legacy(
    source: str | Path,
    target: str | Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy the four legacy files into ``<target>/ble`` without exposing bytes."""
    source_dir = Path(source)
    target_dir = Path(target) / "ble"
    if not source_dir.is_dir():
        raise ConfigError(f"Legacy source directory does not exist: {source_dir}")
    if target_dir.exists() and (target_dir.is_symlink() or not target_dir.is_dir()):
        raise ConfigError("Migration target must be a real directory")

    found: dict[str, bytes] = {}
    for name, filename in LEGACY_NAMES.items():
        path = source_dir / filename
        if not path.exists():
            if name in REQUIRED:
                raise ConfigError(f"Missing required legacy file: {filename}")
            continue
        data = _read_private(path)
        _validate(name, data)
        found[name] = data

    actions: list[dict[str, Any]] = []
    for name, data in found.items():
        destination = target_dir / LEGACY_NAMES[name]
        if destination.exists():
            if destination.read_bytes() == data:
                actions.append({"file": LEGACY_NAMES[name], "action": "unchanged",
                                "bytes": len(data)})
                continue
            if not force:
                raise ConfigError(
                    f"Target already has a different {LEGACY_NAMES[name]}; use force to replace"
                )
            action = "replaced"
        else:
            action = "copied"
        if not dry_run:
            _write_private(destination, data)
        actions.append({"file": LEGACY_NAMES[name], "action": action, "bytes": len(data)})

    if not dry_run:
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            if os.name == "posix":
                raise
    return {
        "ok": True,
        "source": str(source_dir),
        "target": str(target_dir),
        "dry_run": dry_run,
        "files": actions,
    }
