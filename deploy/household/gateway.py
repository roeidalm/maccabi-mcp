import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import stat
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from agent_output import minimize
from relay_template import render_client

PEERS = Path("/run/maccabi-peers/peers.json")
AUTH = Path(os.getenv("DOT_TRUST", "/etc/maccabi-relay-keys/worker.json"))
PORT = str(int(os.getenv("DOT_PORT", "0")))
CACHE = Path("/var/cache/maccabi-catalog")
NO_CACHE = {
    "Cache-Control": "no-store, private",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
NAME = os.environ.get("DOT_HOST", "relay.invalid").lower()
PUBLIC = {"search_doctors", "search_laboratories", "laboratory_details"}
ALLOWED = PUBLIC | {
    "remember_medical_context",
    "recall_medical_context",
    "archive_status",
    "read_record",
    "review_referrals",
    "find_lab_results",
    "session_status",
    "list_documents",
    "read_document_chunk",
    "sync_records",
    "list_appointments",
    "list_clinic_slots",
    "list_slots",
    "prepare_booking",
    "prepare_cancellation",
    "prepare_message",
    "action_status",
}
LOOKUP = "/run/maccabi-catalog-query.sock"
BASE = "https://" + NAME + ":" + PORT


def deny(status=403):
    return Response(status_code=status, headers=NO_CACHE)


def peer(headers):
    def one(k):
        x = headers.getlist(k)
        return x[0] if len(x) == 1 else ""

    if "origin" in headers or "tailscale-funnel-request" in headers:
        return None
    if one("x-forwarded-proto") != "https" or one("x-forwarded-host").lower() != NAME + ":" + PORT:
        return None
    try:
        ip = ipaddress.ip_address(one("x-forwarded-for"))
        if not any(
            ip in ipaddress.ip_network(net) for net in ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
        ):
            return None
        info = json.loads(PEERS.read_text())
        if time.time() < info["expires"] <= time.time() + 30 and str(ip) in info["ips"]:
            return str(ip)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return None


def trusted(ip):
    try:
        info = AUTH.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o027:
            return None
        saved = json.loads(AUTH.read_text())
        if ip not in saved["ips"] or not re.fullmatch("[0-9a-f]{64}", saved["key"]):
            return None
        return bytes.fromhex(saved["key"])
    except (OSError, KeyError, ValueError, TypeError):
        return None


class Challenges:
    def __init__(self):
        self.nonces = {}

    def issue(self, ip):
        now = time.monotonic()
        self.nonces = {k: v for k, v in self.nonces.items() if v[0] > now}
        if (
            sum(peer_ip == ip for _, peer_ip in self.nonces.values()) >= 24
            or len(self.nonces) >= 128
        ):
            return deny(429)
        nonce = secrets.token_hex(32)
        self.nonces[nonce] = (now + 60, ip)
        return JSONResponse(
            {"nonce": nonce, "peer": hashlib.sha256(ip.encode()).hexdigest()}, headers=NO_CACHE
        )

    def verify(self, req, ip, body):
        key = trusted(ip)
        if not key:
            return None
        nonces = req.headers.getlist("x-dot-nonce")
        signatures = req.headers.getlist("x-dot-signature")
        if (
            len(nonces) != 1
            or len(signatures) != 1
            or not re.fullmatch("[0-9a-f]{128}", signatures[0])
        ):
            return None
        nonce = nonces[0]
        expires, peer_ip = self.nonces.get(nonce, (0, None))
        if peer_ip != ip or expires <= time.monotonic():
            return None
        self.nonces.pop(nonce)
        data = "\n".join(
            ("dot-v1", BASE, req.method, req.url.path, nonce, hashlib.sha256(body).hexdigest())
        ).encode()
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(bytes.fromhex(signatures[0]), data)
            return key
        except (ValueError, InvalidSignature):
            return None


def validate(state, name, args):
    if name not in ALLOWED or not isinstance(args, dict):
        raise ValueError
    schema = state.schemas[name]
    if set(args) - set(schema["properties"]) or set(schema.get("required", [])) - set(args):
        raise ValueError
    if any(not isinstance(v, (str, int, type(None))) for v in args.values()):
        raise ValueError
    if name == "find_lab_results" and args.get("source") == "file":
        raise ValueError
    if name == "laboratory_details" and not re.fullmatch("[A-Fa-f0-9]{32,243}", args["branch_key"]):
        raise ValueError
    if name in PUBLIC:
        for item in ("name", "city", "specialty"):
            value = args.get(item, "")
            if (
                not isinstance(value, str)
                or len(value) > 96
                or re.search(r"[^א-ת״׳'״\" ().־\-]", value)
            ):
                raise ValueError
    return args


def directory(name, p):
    if name == "search_laboratories":
        page = p.get("page_number", 1)
        if type(page) is not int or not 1 <= page <= 10:
            raise ValueError
        f = CACHE / f"pages-{page}.json"
    else:
        f = CACHE / ("branch-" + p["branch_key"].lower() + ".json")
    try:
        ft = f.lstat()
        if not stat.S_ISREG(ft.st_mode) or ft.st_mode & 0o022 or ft.st_mtime < time.time() - 86400:
            return {"status": "directory_unavailable"}
        result = json.loads(f.read_text())
        if name == "search_laboratories":
            cached_city = result.pop("catalog_city", None)
            if not cached_city or cached_city != p["city"].strip():
                return {"status": "city_unavailable"}
        result["directory_checked_at"] = datetime.fromtimestamp(ft.st_mtime, UTC).isoformat()
        return result
    except (OSError, ValueError, TypeError):
        return {"status": "directory_unavailable"}


async def lookup(name, args):
    if name not in PUBLIC:
        raise ValueError
    if name != "search_doctors":
        cached = directory(name, args)
        if cached.get("status") in ("ok", "partial"):
            return cached
    async with asyncio.timeout(155):
        reader, writer = await asyncio.open_unix_connection(LOOKUP, limit=4194304)
        try:
            writer.write(json.dumps({"name": name, "arguments": args}).encode() + b"\n")
            await writer.drain()
            data = json.loads(await reader.readline())
            if not isinstance(data, dict):
                raise TypeError
            return data
        finally:
            writer.close()
            await writer.wait_closed()


@asynccontextmanager
async def lifespan(app):
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": "/opt/maccabi-mcp/src",
        "MACCABI_RUN_DIR": os.getenv("MACCABI_RUN_DIR", "/run/maccabi-mcp"),
        "MACCABI_GROUP_ACCESS": "1",
        "HOME": "/tmp",
    }
    spec = StdioServerParameters(
        command="/opt/maccabi-mcp/.venv/bin/python",
        args=["-B", "-s", "-m", "maccabi_mcp.cli", "serve"],
        env=env,
        cwd="/opt/maccabi-mcp",
    )
    async with stdio_client(spec) as (r, w), ClientSession(r, w) as client:
        init = await client.initialize()
        tl = await client.list_tools()
        tools = [
            t.model_dump(mode="json", by_alias=True, exclude_none=True)
            for t in tl.tools
            if t.name in ALLOWED
        ]
        if {t["name"] for t in tools} != set(ALLOWED):
            raise RuntimeError("MCP interface mismatch")
        app.state.client = client
        app.state.init = init
        app.state.tools = tools
        app.state.schemas = {t["name"]: t["inputSchema"] for t in tools}
        app.state.challenges = Challenges()
        app.state.lock = asyncio.Lock()
        yield


async def endpoint(req):
    ip = peer(req.headers)
    if not ip or req.url.query:
        return deny()
    state = req.app.state
    path = req.url.path
    if req.method == "GET" and path == "/task.py":
        return Response(
            render_client(ROOT / "task.py", NAME, int(PORT)),
            media_type="text/plain",
            headers=NO_CACHE,
        )
    if req.method == "GET" and path == "/challenge":
        return state.challenges.issue(ip)
    if (req.method, path) not in (("GET", "/skill"), ("POST", "/mcp")):
        return deny()
    if not trusted(ip):
        return deny()
    body = bytearray()
    async with asyncio.timeout(15):
        async for part in req.stream():
            if len(body) + len(part) > 8192:
                return deny(413)
            body += part
    key = state.challenges.verify(req, ip, body)
    if not key:
        return deny()
    if path == "/skill":
        return Response((ROOT / "SKILL.md").read_bytes(), media_type="text/plain", headers=NO_CACHE)
    if not req.headers.get("content-type", "").startswith("application/json"):
        return deny(400)
    try:
        msg = json.loads(body)
        if msg["jsonrpc"] != "2.0":
            raise ValueError
        op = msg["method"]
        if op == "notifications/initialized":
            return deny(202)
        if type(msg["id"]) is not int:
            raise ValueError
        if op == "initialize":
            data = {
                "serverInfo": {"name": "Maccabi-private", "version": "2"},
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "instructions": state.init.instructions,
            }
        elif op == "tools/list":
            data = {"tools": state.tools}
        elif op == "tools/call":
            name = msg["params"]["name"]
            args = validate(state, name, msg["params"].get("arguments", {}))
            if state.lock.locked():
                return deny(429)
            async with state.lock:
                if name in PUBLIC:
                    result = await lookup(name, args)
                else:
                    tool = await asyncio.wait_for(state.client.call_tool(name, args), timeout=400)
                    if tool.isError or not isinstance(tool.structuredContent, dict):
                        return deny(502)
                    result = minimize(name, args, tool.structuredContent)
            if trusted(ip) != key or peer(req.headers) != ip:
                return deny()
            data = {
                "structuredContent": result,
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            }
        else:
            return deny()
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": data}, headers=NO_CACHE)
    except (AttributeError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return deny(400)
    except Exception:  # noqa: BLE001 - never forward internal details across this boundary
        return deny(503)


def main():
    os.umask(0o077)
    if os.getenv("LISTEN_PID") != str(os.getpid()) or os.getenv("LISTEN_FDS") != "1":
        sys.exit(1)
    if not 1024 <= int(PORT) <= 65535 or NAME.endswith(".invalid"):
        sys.exit("Set the private host and port before starting the relay.")
    render_client(ROOT / "task.py", NAME, int(PORT))
    logging.disable(logging.CRITICAL)
    app = Starlette(
        routes=[Route("/{path:path}", endpoint, methods=["GET", "POST"])], lifespan=lifespan
    )
    uvicorn.run(
        app,
        fd=3,
        proxy_headers=False,
        ws="none",
        access_log=False,
        log_config=None,
        limit_concurrency=24,
        timeout_keep_alive=3,
    )


if __name__ == "__main__":
    main()
