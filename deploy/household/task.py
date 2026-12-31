"""Owner's Dot task client. No private key, ticket or personal data in arguments."""

import hashlib
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://HOST_PLACEHOLDER:PORT_PLACEHOLDER"
HOME = Path(__file__).resolve().parent
KEY = HOME / "device.pem"
VERSION = "2025-03-26"
OPENSSL = "/usr/bin/openssl"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def private_file(path):
    s = path.lstat()
    if not (
        stat.S_ISREG(s.st_mode)
        and stat.S_IMODE(s.st_mode) == 0o600
        and s.st_uid == os.getuid()
        and s.st_nlink == 1
    ):
        raise SystemExit("Unsafe file permissions.")


def setup():
    if not KEY.exists():
        with tempfile.NamedTemporaryFile(dir=HOME) as f:
            subprocess.run(
                [OPENSSL, "genpkey", "-algorithm", "Ed25519"],
                stdout=f,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            os.link(f.name, KEY)
    private_file(KEY)
    der = subprocess.check_output(
        [OPENSSL, "pkey", "-in", str(KEY), "-pubout", "-outform", "DER"], stderr=subprocess.DEVNULL
    )
    # Public SubjectPublicKeyInfo only.
    if len(der) != 44 or der[:12].hex() != "302a300506032b6570032100":
        raise SystemExit("Unsupported public key.")
    return der[12:].hex()


def sign(message):
    private_file(KEY)
    # EdDSA requires a seekable input. This file contains only the nonce and request digest.
    with tempfile.NamedTemporaryFile(dir=HOME) as f:
        f.write(message)
        f.flush()
        return subprocess.check_output(
            [OPENSSL, "pkeyutl", "-sign", "-rawin", "-inkey", str(KEY), "-in", f.name],
            stderr=subprocess.DEVNULL,
        ).hex()


def transport(path, body=None, headers=None, timeout=30):
    headers = {**(headers or {}), "Content-Type": "application/json", "Cache-Control": "no-store"}
    req = urllib.request.Request(BASE + path, data=body, headers=headers)
    try:
        opener = urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())
        )
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(8_388_609)
            if len(raw) > 8_388_608 or resp.url != BASE + path:
                raise ValueError
            return raw.decode()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise SystemExit(f"HTTP {exc.code}. Do not retry a change automatically.") from None


def request(path, body=None, timeout=30):
    challenge = json.loads(transport("/challenge"))["nonce"]
    if not re.fullmatch("[0-9a-f]{64}", challenge):
        raise ValueError
    method = "GET" if body is None else "POST"
    message = "\n".join(
        ("dot-v1", BASE, method, path, challenge, hashlib.sha256(body or b"").hexdigest())
    ).encode()
    return transport(
        path, body, {"X-Dot-Nonce": challenge, "X-Dot-Signature": sign(message)}, timeout
    )


def rpc(method, params, ident=1, timeout=30):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    if ident is not None:
        msg["id"] = ident
    raw = request("/mcp", json.dumps(msg).encode(), timeout)
    if ident is None:
        return
    data = json.loads(raw)
    if data.get("id") != ident or "error" in data:
        raise ValueError
    return data["result"]


def run(args):
    os.umask(0o077)
    s = HOME.stat()
    if s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700:
        raise SystemExit("Install in an owner-only 0700 directory.")
    if args == ["pair"]:
        public = setup()
        hint = json.loads(transport("/challenge"))["peer"]
        if not re.fullmatch("[0-9a-f]{64}", hint):
            raise ValueError
        print("DOT-PUBLIC", public, hint)
        return
    if args in (["check"], ["start"]):
        instructions = request("/skill")
        initial = rpc(
            "initialize",
            {
                "protocolVersion": VERSION,
                "capabilities": {},
                "clientInfo": {"name": "private-task", "version": "2"},
            },
        )
        rpc("notifications/initialized", {}, None)
        listing = rpc("tools/list", {}, 2)
        if args == ["check"]:
            print(
                json.dumps(
                    {
                        "connected": True,
                        "skill": bool(instructions),
                        "tools": sorted(t["name"] for t in listing["tools"]),
                    }
                )
            )
        else:
            print(instructions)
            print(json.dumps(initial, ensure_ascii=False))
            print(json.dumps(listing, ensure_ascii=False))
        return
    if len(args) in (2, 3) and args[0] == "call":
        payload = json.loads(sys.stdin.read(8193) if len(args) == 2 or args[2] == "-" else args[2])
        if not isinstance(payload, dict):
            raise ValueError
        res = rpc("tools/call", {"name": args[1], "arguments": payload}, timeout=425)
        if res.get("isError") or "structuredContent" not in res:
            raise ValueError
        print(json.dumps(res["structuredContent"], ensure_ascii=False))
        return
    raise SystemExit("Use pair (installation only), check, start, or call NAME with JSON on stdin.")


if __name__ == "__main__":
    try:
        run(sys.argv[1:])
    except Exception:  # noqa: BLE001 - avoid printing payloads and private endpoints
        raise SystemExit(
            "Connection or verification failed. Never retry an uncertain change."
        ) from None
