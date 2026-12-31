"""Owner CLI. Pair only a public key from the verified, existing private task."""

import fcntl
import grp
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DEST = Path("/etc/maccabi-relay-keys/worker.json")


def install():
    global DEST
    base = DEST.parent
    if len(sys.argv) == 3 and re.fullmatch("[a-z][a-z0-9]{1,15}", sys.argv[2]):
        DEST = base / sys.argv.pop() / "worker.json"
    if os.geteuid() != 0 or sys.argv[1:] not in (["add"], ["remove"], ["status"]):
        raise SystemExit("Root only. Use add, remove, status.")
    lock = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(lock, fcntl.LOCK_EX)
    if sys.argv[1] == "status":
        print("Paired" if DEST.exists() else "Disabled")
        return
    if sys.argv[1] == "remove":
        DEST.unlink(missing_ok=True)
        print("Access disabled")
        return
    if DEST.exists():
        raise SystemExit("Revoke the existing pairing before adding a new one.")
    parts = sys.stdin.readline(255).strip().split()
    if (
        len(parts) != 3
        or parts[0] != "DOT-PUBLIC"
        or not all(re.fullmatch("[a-f0-9]{64}", p) for p in parts[1:])
    ):
        raise SystemExit("Use the verified DOT-PUBLIC line only")
    _, key, hint = parts
    tag = (base / "tag").read_text().strip()
    if not re.fullmatch("tag:[a-z0-9-]+", tag):
        raise SystemExit("Missing tag")
    snap = json.loads(
        subprocess.check_output(["/usr/bin/tailscale", "status", "--json"], timeout=8)
    )
    candidates = [
        peer
        for peer in (snap.get("Peer") or {}).values()
        if peer.get("Online")
        and not peer.get("Expired")
        and tag in (peer.get("Tags") or [])
        and any(hashlib.sha256(ip.encode()).hexdigest() == hint for ip in peer["TailscaleIPs"])
    ]
    if len(candidates) != 1 or snap.get("BackendState") != "Running":
        raise SystemExit("No unique live tagged node")
    for existing in base.rglob("worker.json"):
        old = json.loads(existing.read_text())
        if old["key"] == key or set(old["ips"]).intersection(candidates[0]["TailscaleIPs"]):
            raise SystemExit("Each cloud device and key may serve only one member.")
    os.umask(0o077)
    with tempfile.NamedTemporaryFile(dir=DEST.parent) as f:
        f.write(json.dumps({"key": key, "ips": candidates[0]["TailscaleIPs"]}).encode())
        f.flush()
        os.fchown(f.fileno(), 0, grp.getgrnam("maccabi-peers").gr_gid)
        os.fchmod(f.fileno(), 0o640)
        os.link(f.name, DEST)
    print("One task paired on one tailnet device.")


if __name__ == "__main__":
    install()
