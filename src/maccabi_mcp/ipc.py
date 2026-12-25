"""Local-only messages. The model-facing client has no owner operations."""

import asyncio
import json
import os
import stat
from pathlib import Path

PATH = Path(os.environ.get("MACCABI_RUN_DIR", Path.home() / ".local" / "state" / "maccabi-mcp"))
MAX_PACKET = 256 * 1024
OWNER = frozenset(
    {"login", "otp", "wait", "profile", "bind", "logout", "review", "approve", "discard"}
)
TOOLS = frozenset(
    {"status", "outcome", "labs", "appointments", "slots", "record", "book", "cancel", "message"}
)


def socket_path(owner: bool) -> Path:
    return PATH / ("owner.sock" if owner else "tools.sock")


def check_directory(*, tools_client=False) -> None:
    info = PATH.lstat()
    shared = os.getenv("MACCABI_GROUP_ACCESS") == "1"
    allowed = 0o010 if shared else 0
    if shared and tools_client:
        if info.st_gid != os.getegid():
            raise PermissionError("Unexpected group.")
    elif info.st_uid != os.geteuid():
        raise PermissionError("Unexpected owner.")
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 & ~allowed:
        raise PermissionError("Expected a private owner-only directory.")


def encode(data: dict) -> bytes:
    result = json.dumps(data, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    return result if len(result) < MAX_PACKET else b'{"status":"result_too_large"}\n'


async def request(op: str, *, owner: bool = False, **params) -> dict:
    if op not in (OWNER if owner else TOOLS | {"directory"}):
        return {"status": "unsupported"}
    try:
        if not owner and os.getenv("MACCABI_DESKTOP") == "1":
            base = Path("/run/maccabi-desktop")
            info = base.lstat()
            if info.st_uid or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
                raise PermissionError("Expected a root-owned directory.")
            address = base / ("directory.sock" if op == "directory" else "tools.sock")
        else:
            check_directory(tools_client=not owner)
            address = PATH / "directory.sock" if op == "directory" else socket_path(owner)
        async with asyncio.timeout(145):
            reader, writer = await asyncio.open_unix_connection(address, limit=MAX_PACKET)
            try:
                writer.write(encode({"op": op, "params": params}))
                await writer.drain()
                return json.loads(await reader.readline())
            finally:
                writer.close()
    except (OSError, ValueError, TimeoutError):
        return {
            "status": "service_unavailable",
            "instruction": "Owner should check the local service. Do not retry any action.",
        }


async def run_service(portal) -> None:
    import fcntl
    import signal

    os.umask(0o077)
    PATH.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory()
    lock = (PATH / "lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    guard = asyncio.Lock()
    directory_guard = asyncio.Lock()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def handle(reader, writer, owner=False):
        result = {"status": "invalid_request"}
        try:
            msg = json.loads(await asyncio.wait_for(reader.readline(), 5))
            op = msg["op"]
            if owner == "directory":
                if op == "directory" and not directory_guard.locked():
                    from .directory import search_doctors

                    async with asyncio.timeout(120), directory_guard:
                        result = await search_doctors(**msg["params"])
                else:
                    result = {"status": "directory_busy_or_invalid_request"}
            elif op in (OWNER if owner else TOOLS) and isinstance(msg["params"], dict):
                async with asyncio.timeout(138), guard:
                    result = await portal.dispatch(op, msg["params"])
        except Exception:  # noqa: BLE001 - never expose inputs in diagnostics
            # Browser errors may contain full pages, URLs or text entered into a form.
            result = {
                "status": "unknown" if owner else "unavailable",
                "instruction": "Review manually in Maccabi Online. Do not retry actions.",
            }
        try:
            writer.write(encode(result))
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    def connect(owner):
        return lambda reader, writer: asyncio.create_task(handle(reader, writer, owner))

    directory_socket = PATH / "directory.sock"
    directory_socket.unlink(missing_ok=True)
    for owner in (False, True):
        socket_path(owner).unlink(missing_ok=True)
    try:
        async with (
            await asyncio.start_unix_server(
                connect("directory"), directory_socket, limit=MAX_PACKET
            ),
            await asyncio.start_unix_server(connect(True), socket_path(True), limit=MAX_PACKET),
            await asyncio.start_unix_server(connect(False), socket_path(False), limit=MAX_PACKET),
        ):
            if os.getenv("MACCABI_GROUP_ACCESS") == "1":
                socket_path(False).chmod(0o660)
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), 5)
                except TimeoutError:
                    async with guard:
                        await portal.expire()
    finally:
        await portal.close()
        directory_socket.unlink(missing_ok=True)
        for owner in (True, False):
            socket_path(owner).unlink(missing_ok=True)
        lock.close()
