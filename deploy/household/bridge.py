"""Pass authorized calls to the installed MCP over stdio. No persistence or network listener."""

import asyncio
import json
import os
import pwd
import re
import socket
import struct
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_output import minimize

UID = pwd.getpwnam(os.environ.get("MC_GATEWAY_USER", "maccabi-dispatch")).pw_uid
SCHEMA = Path("/opt/maccabi-mcp/dispatcher/tools.json")
MEMBER = os.getenv("MC_MEMBER", "owner")
REGISTRY = Path("/etc/maccabi-routes")


def bound(subject):
    if MEMBER == "owner":
        return subject == "owner"
    if not isinstance(subject, str) or not re.fullmatch("[a-f0-9]{64}", subject):
        return False
    p = REGISTRY / (subject + ".route")
    try:
        return p.lstat().st_uid == 0 and not p.is_symlink() and p.read_text().strip() == MEMBER
    except OSError:
        return False


def allowed(writer):
    peer = writer.get_extra_info("socket")
    pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != UID:
        return False
    proc = Path("/proc") / str(pid)
    group = (proc / "cgroup").read_text().strip()
    parent = (proc / "stat").read_text().rsplit(")", 1)[-1].split()[1]
    unit = os.environ.get("MC_GATEWAY_UNIT", "")
    if not re.fullmatch(r"[A-Za-z0-9_@.-]+\.service", unit):
        return False
    if group != "0::/system.slice/" + unit:
        return False
    # Require the direct system service, or a single explicitly configured launcher.
    launcher = os.environ.get("MC_GATEWAY_LAUNCHER")
    if not launcher:
        return parent == "1"
    if parent == "1":
        return False
    ancestor = Path("/proc") / parent
    return (
        (ancestor / "cgroup").read_text().strip() == group
        and (ancestor / "comm").read_text().strip() == launcher
        and (ancestor / "stat").read_text().rsplit(")", 1)[-1].split()[1] == "1"
    )


async def run():
    schema = json.loads(SCHEMA.read_text())
    env = {
        "MACCABI_RUN_DIR": os.environ.get("MACCABI_RUN_DIR", "/run/maccabi-mcp"),
        "MACCABI_GROUP_ACCESS": "1",
        "MACCABI_BROWSER_CHANNEL": "chrome",
        "LANG": "C.UTF-8",
        "HOME": "/tmp",
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": "/opt/maccabi-mcp/src",
    }
    params = StdioServerParameters(
        command="/opt/maccabi-mcp/.venv/bin/python",
        args=["-B", "-s", "-m", "maccabi_mcp.cli", "serve"],
        env=env,
        cwd="/opt/maccabi-mcp",
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        tools = {t.name for t in (await client.list_tools()).tools}
        assert tools == set(schema)
        guard = asyncio.Lock()

        async def handle(reader, writer):
            reply = {"status": "not_authorized"}
            try:
                if allowed(writer):
                    line = await asyncio.wait_for(reader.readline(), 5)
                    data = json.loads(line)
                    name = data.get("name")
                    args = data.get("arguments")
                    subject = data.get("subject")
                    if (
                        bound(subject)
                        and name in tools
                        and isinstance(args, dict)
                        and set(args) <= set(schema[name]["parameters"]["properties"])
                    ):
                        async with guard, asyncio.timeout(400):
                            result = await client.call_tool(name, args)
                            reply = (
                                {"status": "unavailable"}
                                if result.isError
                                else minimize(name, args, result.structuredContent)
                            )
                            if not bound(subject):
                                reply = {"status": "not_authorized"}
                    else:
                        reply = {"status": "invalid_input"}
            except Exception:  # noqa: BLE001 - never forward internal details across this boundary
                reply = {
                    "status": "unavailable",
                    "instruction": "Do not retry any uncertain action.",
                }
            try:
                writer.write(
                    json.dumps(reply, ensure_ascii=False, allow_nan=False).encode() + b"\n"
                )
                await writer.drain()
            except (ConnectionError, OSError):
                return
            finally:
                writer.close()

        listener = socket.socket(fileno=3)
        async with await asyncio.start_unix_server(handle, sock=listener, limit=16384) as server:
            await server.serve_forever()


if __name__ == "__main__":
    assert int(os.environ["LISTEN_PID"]) == os.getpid()
    asyncio.run(run())
