"""Single-owner snapshot, serialized only in memory and sealed before writing.

The portal service serializes updates. Its private directory and its systemd
credential are provisioned separately, outside the checkout.
"""

import json
import os
import secrets
import stat
from contextlib import contextmanager, suppress
from pathlib import Path

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NAME = "snapshot.enc"
_CREDENTIAL = "maccabi-archive-key"
_AAD = b"maccabi-mcp/archive/v1"
_LIMIT = 64 * 1024 * 1024
_NONCE = 12
_TAG = 16


class ArchiveError(RuntimeError):
    """Unavailable or invalid archive. Never include private details."""


def configured() -> bool:
    """Presence of the opt-in setting alone does not imply a usable archive."""
    return bool(os.getenv("MACCABI_ARCHIVE_DIR"))


@contextmanager
def _directory(setting: str):
    path = Path(os.getenv(setting, ""))
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if setting == "MACCABI_ARCHIVE_DIR":
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError
        elif info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
            raise ValueError
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str, limit: int) -> bytes:
    owners = (0, os.geteuid()) if name == _CREDENTIAL else (os.geteuid(),)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        parent = os.fstat(directory)
        # systemd can publish root-owned credentials with a named service-user
        # ACL. The ACL mask appears as group bits in stat, even for group::---.
        systemd_acl = (
            name == _CREDENTIAL
            and parent.st_uid == parent.st_gid == info.st_uid == info.st_gid == 0
            and stat.S_IMODE(parent.st_mode) == 0o550
            and stat.S_IMODE(info.st_mode) == 0o440
        )
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in owners
            or info.st_nlink != 1
            or (not systemd_acl and stat.S_IMODE(info.st_mode) not in (0o400, 0o600))
            or not 0 < info.st_size <= limit
        ):
            raise ValueError
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError
        return data
    finally:
        os.close(fd)


def _access(operation, *args):
    try:
        with _directory("CREDENTIALS_DIRECTORY") as credentials:
            key = _read(credentials, _CREDENTIAL, 32)
        if len(key) != 32:
            raise ValueError
        with _directory("MACCABI_ARCHIVE_DIR") as directory:
            return operation(directory, AESGCM(key), *args)
    except (
        InvalidTag,
        UnsupportedAlgorithm,
        OSError,
        ValueError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        # Keep exceptions containing paths, JSON excerpts or private values local.
        pass
    raise ArchiveError("Encrypted archive unavailable.")


def _open_snapshot(directory: int, cipher: AESGCM) -> dict | None:
    try:
        sealed = _read(directory, _NAME, _LIMIT + _NONCE + _TAG)
    except FileNotFoundError:
        return None
    data = json.loads(cipher.decrypt(sealed[:_NONCE], sealed[_NONCE:], _AAD))
    if not isinstance(data, dict):
        raise TypeError
    return data


def load() -> dict | None:
    """None means only that no snapshot exists with otherwise valid settings."""
    return _access(_open_snapshot)


def _replace(directory: int, sealed: bytes) -> None:
    name = f".snapshot-{secrets.token_hex(16)}.enc"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(sealed)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, _NAME, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)


def _seal_snapshot(directory: int, cipher: AESGCM, data: dict) -> None:
    _open_snapshot(directory, cipher)
    if not isinstance(data, dict):
        raise TypeError
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(raw) > _LIMIT:
        raise ValueError
    nonce = secrets.token_bytes(_NONCE)
    _replace(directory, nonce + cipher.encrypt(nonce, raw, _AAD))


def save(data: dict) -> None:
    """Do not replace an unreadable snapshot, including after loss of its key."""
    _access(_seal_snapshot, data)
