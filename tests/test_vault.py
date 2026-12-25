"""Use only a synthetic credential and a mocked 1Password CLI."""

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from maccabi_mcp import vault

REF = "op://Dedicated Vault/Test.Item/username"
TOKEN = "synthetic-test-credential"
IDENTIFIER = "0" * 9


@pytest.fixture
def host(monkeypatch, tmp_path):
    cli = tmp_path / "op"
    cli.touch(mode=0o700)
    monkeypatch.setattr(vault, "_OP", cli)
    monkeypatch.setenv("MACCABI_OP_USERNAME_REF", REF)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    credential = tmp_path / "maccabi-op-token"
    credential.write_text(TOKEN + "\n")
    process = Mock(returncode=0)
    process.communicate = AsyncMock(return_value=(IDENTIFIER.encode(), None))
    process.wait = AsyncMock()
    start = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    return credential, start


def test_configuration_check_reads_no_secrets(host, monkeypatch):
    _, start = host
    monkeypatch.setattr(Path, "open", Mock(side_effect=AssertionError("file opened")))
    assert vault.configured()
    start.assert_not_awaited()


async def test_single_field_minimal_environment(host, monkeypatch, capsys):
    _, start = host
    for key in ("OP_SERVICE_ACCOUNT_TOKEN", "OP_CONNECT_TOKEN", "OP_CONNECT_HOST", "OP_DEBUG"):
        monkeypatch.setenv(key, "not-inherited")
    assert await vault.read_identifier() == IDENTIFIER
    start.assert_awaited_once_with(
        str(vault._OP),
        "read",
        "--no-newline",
        "--cache=false",
        REF,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "OP_SERVICE_ACCOUNT_TOKEN": TOKEN},
    )
    assert os.getenv("OP_SERVICE_ACCOUNT_TOKEN") == "not-inherited"
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "op://vault/item/password",
        "op://vault/item/other/username",
        "op://vault/item/username?attribute=otp",
        "op://vault/item/username\n",
        "op://vault/../username",
        "op:// /item/username",
        "--out-file=/tmp/test",
        "op://vault/item/username --debug",
        "op://vault/%2fitem/username",
    ],
)
async def test_fixed_username_only(host, monkeypatch, reference):
    _, start = host
    monkeypatch.setenv("MACCABI_OP_USERNAME_REF", reference)
    assert not vault.configured()
    with pytest.raises(vault.VaultUnavailable):
        await vault.read_identifier()
    start.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "empty", "link", "cli", "relative"])
async def test_incomplete_host_setup(host, monkeypatch, case):
    credential, start = host
    if case == "missing":
        credential.unlink()
    elif case == "empty":
        credential.write_bytes(b"")
    elif case == "link":
        credential.unlink()
        credential.symlink_to(vault._OP)
    elif case == "cli":
        vault._OP.chmod(0o600)
    else:
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", "relative")
    assert not vault.configured()
    with pytest.raises(vault.VaultUnavailable):
        await vault.read_identifier()
    start.assert_not_awaited()


@pytest.mark.parametrize("bad", [b"\xff", b"\x00", b"bad\nvalue", b"  ", b"\n"])
async def test_invalid_token_not_forwarded(host, bad):
    credential, start = host
    credential.write_bytes(bad)
    with pytest.raises(vault.VaultUnavailable):
        await vault.read_identifier()
    start.assert_not_awaited()


@pytest.mark.parametrize(
    "output",
    [
        b"",
        b"0" * 8,
        b"0" * 10,
        b"0" * 9 + b"\n",
        b"0" * 8 + b"x",
        ("٠" * 9).encode(),
    ],
)
async def test_identifier_must_be_exact(host, output):
    _, start = host
    start.return_value.communicate.return_value = (output, None)
    with pytest.raises(vault.VaultUnavailable):
        await vault.read_identifier()


@pytest.mark.parametrize("failure", ["launch", "exit", "read", "timeout"])
async def test_failures_are_sanitized(host, monkeypatch, failure, capsys):
    _, start = host
    process = start.return_value
    if failure == "launch":
        start.side_effect = OSError(TOKEN)
    elif failure == "exit":
        process.returncode = 1
    elif failure == "read":
        monkeypatch.setattr(Path, "read_text", Mock(side_effect=PermissionError(TOKEN)))
    else:
        process.returncode = None
        process.communicate.side_effect = asyncio.Event().wait
        monkeypatch.setattr(vault, "_TIMEOUT", 0.01)
    with pytest.raises(vault.VaultUnavailable) as exc:
        await vault.read_identifier()
    assert str(exc.value) == "1Password identifier unavailable."
    assert exc.value.__context__ is None
    assert capsys.readouterr() == ("", "")
    if failure == "timeout":
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()


async def test_cancellation_reaps_the_child(host):
    _, start = host
    process = start.return_value
    process.returncode = None
    process.communicate.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await vault.read_identifier()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
