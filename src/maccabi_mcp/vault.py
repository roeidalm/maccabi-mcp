"""Resolve the owner's fixed username reference through a dedicated service account."""

import asyncio
import os
import re
import stat
from contextlib import suppress
from pathlib import Path

_OP = Path("/usr/bin/op")
_TIMEOUT = 10
_REFERENCE = re.compile(r"op://([A-Za-z0-9_. -]+)/([A-Za-z0-9_. -]+)/username")


class VaultUnavailable(RuntimeError):
    """The configured identity could not be retrieved or validated."""


def _settings() -> tuple[str, Path] | None:
    reference = os.getenv("MACCABI_OP_USERNAME_REF", "")
    match = _REFERENCE.fullmatch(reference)
    if not match or any(s.strip() != s or s in {".", ".."} for s in match.groups()):
        return None
    credential = Path(os.getenv("CREDENTIALS_DIRECTORY", "")) / "maccabi-op-token"
    if not credential.is_absolute():
        return None
    try:
        info = credential.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and 0 < info.st_size <= 65536
            and os.access(credential, os.R_OK)
            and _OP.is_file()
            and os.access(_OP, os.X_OK)
        ):
            return reference, credential
    except OSError:
        pass
    return None


def configured() -> bool:
    """Check host configuration without reading a credential or contacting 1Password."""
    return _settings() is not None


async def _lookup(reference: str, credential: Path) -> str | None:
    token = credential.read_text(encoding="ascii").rstrip("\r\n")
    if not re.fullmatch(r"[!-~]+", token):
        return None
    proc = await asyncio.create_subprocess_exec(
        str(_OP),
        "read",
        "--no-newline",
        "--cache=false",
        reference,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={
            "HOME": str(Path.home()),
            "PATH": "/usr/bin:/bin",
            "OP_SERVICE_ACCOUNT_TOKEN": token,
        },
    )
    try:
        async with asyncio.timeout(_TIMEOUT):
            output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    if proc.returncode == 0 and re.fullmatch(rb"[0-9]{9}", output):
        return output.decode("ascii")
    return None


async def read_identifier() -> str:
    """Return just the nine-digit username. Never pass the token to the browser."""
    settings = _settings()
    if settings:
        try:
            identifier = await _lookup(*settings)
            if identifier is not None:
                return identifier
        except (OSError, RuntimeError, ValueError):
            # Do not propagate process diagnostics, partial output or the credential path.
            pass
    raise VaultUnavailable("1Password identifier unavailable.")
