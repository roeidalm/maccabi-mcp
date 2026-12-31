#!/usr/bin/python3 -IB
"""One Linux security boundary per household member. Operator-only, no network login."""

import fcntl
import getpass
import grp
import hashlib
import json
import os
import pwd
import re
import secrets
import subprocess as sp
import sys
import tempfile
from pathlib import Path

STORE = Path("/etc/maccabi-profiles")
REGISTRY = Path("/etc/maccabi-routes")
TRUST = Path("/etc/maccabi-relay-keys")
RELAY = Path("/opt/maccabi-relay")


def run(*args, **kw):
    return sp.run(list(map(str, args)), check=True, **kw)


def write(path, data, group=None):
    if path.is_symlink():
        raise ValueError
    with tempfile.NamedTemporaryFile(dir=path.parent) as f:
        f.write(data.encode())
        f.flush()
        if group:
            os.fchown(f.fileno(), 0, grp.getgrnam(group).gr_gid)
            os.fchmod(f.fileno(), 0o640)
        os.link(f.name, path)


def actor_hash(platform, sender):
    if platform not in ("telegram", "discord") or not re.fullmatch("[0-9]{4,23}", sender):
        raise ValueError
    return hashlib.sha256((platform + ":" + sender).encode()).hexdigest()


def main():
    if os.geteuid() != 0 or len(sys.argv) < 3:
        raise SystemExit(
            "Root only. create|status|console|hermes|unlink-hermes|dot-setup|dot-pair|unlink-dot MEMBER ..."
        )
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(PATH="/usr/sbin:/usr/bin:/sbin:/bin", LANG="C.UTF-8")
    os.chdir("/")
    op, m, *args = sys.argv[1:]
    if not re.fullmatch("[a-z][a-z0-9]{1,15}", m) or m in (
        "root",
        "owner",
        "default",
        "main",
        "catalog",
        "public",
    ):
        raise ValueError
    fd = os.open(STORE, os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(fd, fcntl.LOCK_EX)
    conf = STORE / m
    key = conf / "key.cred"
    home = Path("/var/lib/maccabi-profile-" + m)
    client = "reader-" + m
    daemon = "profile-" + m
    unit = "maccabi-profile@" + m + ".service"
    route = "maccabi-profile-dispatch@" + m
    if op == "create" and not args:
        if (
            conf.exists()
            or home.exists()
            or any(x.pw_name in (client, daemon) for x in pwd.getpwall())
        ):
            raise SystemExit(
                "Member already exists or needs manual recovery. No replacements allowed."
            )
        conf.mkdir(mode=0o700)
        for user in (client, daemon):
            run(
                "useradd",
                "--system",
                "--no-create-home",
                "--home-dir",
                home if user == daemon else "/nonexistent",
                "--user-group",
                "--shell",
                "/usr/sbin/nologin",
                user,
            )
        run("install", "-d", "-o", daemon, "-g", client, "-m", "0700", home, home / "archive")
        run(
            "systemd-creds",
            "encrypt",
            "--name=maccabi-archive-key",
            "-",
            key,
            input=secrets.token_bytes(32),
        )
        key.chmod(0o600)
        run("systemctl", "enable", "--now", unit)
        print("Isolated profile ready. No account is linked until an owner login and first sync.")
        return
    if (
        not key.is_file()
        or key.is_symlink()
        or key.stat().st_uid != 0
        or key.stat().st_mode & 0o077
    ):
        raise SystemExit("No trusted member configuration")
    if op == "status":
        run("systemctl", "is-active", unit)
        print(
            "DM binding count:", sum(p.read_text().strip() == m for p in REGISTRY.glob("*.route"))
        )
        print("Dot registered:", (TRUST / m / "worker.json").is_file())
    elif (
        op == "console"
        and args
        and args[0]
        in {
            "serve",
            "status",
            "archive-status",
            "login",
            "authorize",
            "approve-document",
            "review",
            "logout",
            "sync",
            "sync-history",
            "sync-report",
            "sync-attachments",
        }
    ):
        who = client if args[0] in {"serve", "status", "archive-status"} else daemon
        os.close(fd)
        os.execv(
            "/usr/sbin/runuser",
            [
                "runuser",
                "-u",
                who,
                "-g",
                client,
                "--",
                "/usr/bin/env",
                "-i",
                "PATH=/usr/bin:/bin",
                "LANG=C.UTF-8",
                "HOME=" + str(home if who == daemon else "/nonexistent"),
                "MACCABI_GROUP_ACCESS=1",
                "MACCABI_RUN_DIR=/run/maccabi-profile-" + m,
                "MACCABI_BROWSER_CHANNEL=chrome",
                "PYTHONPATH=/opt/maccabi-mcp/src",
                "/opt/maccabi-mcp/.venv/bin/python",
                "-B",
                "-m",
                "maccabi_mcp.cli",
                *args,
            ],
        )
    elif op in ("hermes", "unlink-hermes") and len(args) == 1:
        if not sys.stdin.isatty():
            raise SystemExit("Use a private operator terminal.")
        subject = actor_hash(
            args[0], getpass.getpass("Verified direct-message sender ID: ").strip()
        )
        path = REGISTRY / (subject + ".route")
        if op == "hermes":
            if not re.fullmatch(r"[a-z][a-z0-9]{1,15}", m):
                raise ValueError
            if path.exists():
                raise SystemExit("Existing identity cannot be moved implicitly.")
            run("systemctl", "enable", "--now", route + ".socket")
            write(path, m + "\n", "maccabi-routing")
        else:
            if path.read_text().strip() != m:
                raise ValueError
            path.unlink()
        print("DM registry updated. Platform allowlists remain separate.")
    elif op == "dot-setup" and len(args) == 1:
        port = int(args[0])
        if not 1024 <= port <= 65535:
            raise ValueError
        sys.path.insert(0, str(RELAY))
        from relay_template import render_client

        hosts = [
            line.removeprefix("DOT_HOST=")
            for line in Path("/etc/maccabi-relay/config").read_text().splitlines()
            if line.startswith("DOT_HOST=")
        ]
        if len(hosts) != 1:
            raise ValueError
        source = render_client(RELAY / "task.py", hosts[0], port)
        cfg = json.loads(sp.check_output(["tailscale", "serve", "status", "--json"]))
        if any(cfg.get("AllowFunnel", {}).values()) or str(port) in cfg.get("TCP", {}):
            raise SystemExit("Port in use or Funnel enabled.")
        if any(
            ("DOT_PORT=" + str(port)) in p.read_text().splitlines()
            for p in STORE.glob("*/dot.conf")
        ):
            raise SystemExit("Port assigned.")
        if not (TRUST / m).exists():
            run("install", "-d", "-o", "root", "-g", "maccabi-peers", "-m", "0710", TRUST / m)
        write(conf / "dot.conf", "DOT_PORT=" + str(port) + "\n")
        run("systemctl", "enable", "--now", "maccabi-profile-relay@" + m + ".socket")
        run(
            "tailscale",
            "serve",
            "--bg",
            "--https=" + str(port),
            "unix:/run/maccabi-profile-relay-" + m + ".sock",
        )
        print("Verify installed client SHA256:", hashlib.sha256(source).hexdigest())
    elif op in ("dot-pair", "unlink-dot") and not args:
        if not (conf / "dot.conf").is_file():
            raise ValueError
        run(
            "/usr/bin/python3",
            "-IB",
            "/opt/maccabi-relay/trust.py",
            "add" if op == "dot-pair" else "remove",
            m,
        )
    else:
        raise ValueError


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sp.CalledProcessError, KeyError):
        raise SystemExit(
            "Operation refused or incomplete. Check the private configuration."
        ) from None
