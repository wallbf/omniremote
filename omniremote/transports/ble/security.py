"""Private key storage, static identity and the bounded pairing window."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import stat

from bumble import pairing, smp
from bumble.keys import JsonKeyStore

MAC_PATTERN = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def mac(value: str) -> str:
    value = value.upper().removesuffix("/P")
    if not MAC_PATTERN.fullmatch(value):
        raise ValueError("Expected a colon-separated Bluetooth address")
    return value


def secure_chmod_fd(fd: int, mode: int = 0o600) -> None:
    """Apply POSIX permissions; tolerate Windows' limited chmod semantics."""
    try:
        os.fchmod(fd, mode)
    except (AttributeError, NotImplementedError):
        if os.name == "posix":
            raise
    except OSError:
        if os.name == "posix":
            raise


def secure_chmod_path(path: Path, mode: int = 0o600) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        if os.name == "posix":
            raise


def ensure_private_directory(directory: Path) -> None:
    if directory.exists():
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError("State directory must be a real directory, not a symlink")
    else:
        directory.mkdir(mode=0o700, parents=True)
    secure_chmod_path(directory, 0o700)


def private_file(path: Path, create: bool = False) -> int:
    flags = os.O_RDWR | _O_NOFOLLOW
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("Expected a regular private file")
        secure_chmod_fd(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW
    fd = os.open(temp, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        secure_chmod_fd(stream.fileno(), 0o600)
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    secure_chmod_path(path, 0o600)


def persistent_identity(directory: Path) -> str:
    path = directory / "static-addr"
    if not path.exists():
        address = bytearray(secrets.token_bytes(6))
        address[0] |= 0xC0
        with os.fdopen(private_file(path, create=True), "w") as stream:
            stream.write(":".join(f"{byte:02X}" for byte in address) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    with os.fdopen(private_file(path), "r") as stream:
        address = mac(stream.read().strip())
    bits = int(address.replace(":", ""), 16)
    if bits >> 46 != 3 or bits & ((1 << 46) - 1) in (0, (1 << 46) - 1):
        raise RuntimeError("Existing static-addr is not a valid random static address")
    return address


def local_irk(directory: Path) -> bytes:
    # Generated and consumed only locally.  An existing BlueZ irk.bin is never
    # read or modified.
    path = directory / "bumble-irk.bin"
    try:
        fd = private_file(path, create=True)
    except FileExistsError:
        fd = private_file(path)
        created = False
    else:
        created = True
    with os.fdopen(fd, "r+b") as stream:
        if created:
            stream.write(secrets.token_bytes(16))
            stream.flush()
            os.fsync(stream.fileno())
        stream.seek(0)
        value = stream.read(17)
    if len(value) != 16:
        raise RuntimeError("Invalid local identity key file; refusing to replace")
    return value


class SecureKeyStore(JsonKeyStore):
    async def save(self, db: object) -> None:
        write_json(Path(self.filename), db)


class WindowDelegate(pairing.PairingDelegate):
    def __init__(self, daemon: object) -> None:
        distribution = self.KeyDistribution(3)  # EncKey | IdKey; never LinkKey.
        super().__init__(
            io_capability=self.NO_OUTPUT_NO_INPUT,
            local_initiator_key_distribution=distribution,
            local_responder_key_distribution=distribution,
        )
        self.daemon = daemon

    async def accept(self) -> bool:
        return bool(self.daemon.pairing_open())

    async def confirm(self, auto: bool = False) -> bool:
        return bool(self.daemon.pairing_open())


class SecureSession(smp.Session):
    async def on_smp_pairing_request_command_async(self, command: object) -> None:
        # PairingConfig.sc is only a capability, so explicitly prevent a
        # legacy pairing downgrade and shortened keys.
        needed = smp.AuthReq.SC | smp.AuthReq.BONDING
        if (
            command.auth_req & needed != needed
            or command.maximum_encryption_key_size != 16
        ):
            self.send_pairing_failed(smp.ErrorCode.AUTHENTICATION_REQUIREMENTS)
            return
        await super().on_smp_pairing_request_command_async(command)


class SecureManager(smp.Manager):
    def __init__(self, device: object, daemon: object) -> None:
        self.daemon = daemon
        super().__init__(
            device,
            lambda _: pairing.PairingConfig(
                sc=True,
                mitm=False,
                bonding=True,
                delegate=WindowDelegate(daemon),
                identity_address_type=pairing.PairingConfig.AddressType.RANDOM,
            ),
        )
        self.session_proxy = SecureSession

    async def on_pairing(self, session: object, identity_address: object, keys: object) -> None:
        # Check the SMP identity, including a resolved RPA, before writing keys.
        address = identity_address or session.connection.peer_address
        accepted = (
            self.daemon.matches_peer(address)
            and session.sc
            and session.bonding
            and keys.link_key is None
        )
        if not accepted:
            await self.daemon.remove_bond(str(address))
            self.daemon.authorized = False
            await session.connection.disconnect()
            return
        await super().on_pairing(session, identity_address, keys)
        self.daemon.authorized = True
        self.daemon.pair_deadline = 0
        self.daemon.restore_subscriptions(session.connection)
        self.daemon.persist_subscriptions(session.connection)
