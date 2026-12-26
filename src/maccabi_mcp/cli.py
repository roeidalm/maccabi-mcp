"""Owner console and transport entry points. Never take secrets in argv."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import unicodedata
from getpass import getpass

from .ipc import request, run_service, synchronize


def show(result):
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(
        "".join(
            char
            if char == "\n" or not unicodedata.category(char).startswith("C")
            else f"\\u{ord(char):04x}"
            for char in text
        ),
        flush=True,
    )


def read_id(args):
    if args.stdin_id:
        if sys.stdin.isatty():
            raise ValueError("Use a pipe for --stdin-id.")
        return sys.stdin.readline(64).strip()
    if args.op_item:
        return subprocess.check_output(
            ["op", "item", "get", args.op_item, "--fields", "username"],
            stderr=subprocess.DEVNULL,
            timeout=60,
            text=True,
        ).strip()
    if not sys.stdin.isatty():
        raise ValueError("Use an interactive terminal.")
    return getpass("Maccabi ID (hidden): ").strip()


async def owner(op, **params):
    return await request(op, owner=True, **params)


async def login(args):
    current = await owner("status")
    if (
        current["status"] == "profile_review_required"
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        return await authorize()
    if current["status"] != "login_required":
        show(current)
        return int(current["status"] != "connected")
    if args.method == "sms" and not sys.stdin.isatty():
        raise ValueError("SMS requires a terminal.")
    use_vault = args.vault or (
        current.get("vault_configured") and not args.stdin_id and not args.op_item
    )
    state = await owner("login", ident=None if use_vault else read_id(args), method=args.method)
    show(state)
    if state["status"] == "connected":
        return 0
    if state["status"] == "otp_required":
        if not sys.stdin.isatty():
            print("Finish verification in the private owner console.")
            return 1
        state = await owner("otp", code=getpass("Maccabi one-time code (hidden): ").strip())
        if state["status"] != "verifying":
            show(state)
            return 1
    if state["status"] not in (
        "verifying",
        "finish_in_browser",
        "approve_on_phone",
        "awaiting_phone_redirect",
    ):
        return 1
    state = await owner("wait")
    show(state)
    if state["status"] != "profile_review_required":
        return 1
    if sys.stdin.isatty() and sys.stdout.isatty():
        return await authorize()
    print("Run maccabi-mcp authorize in a private terminal within two minutes.")
    return 0


async def authorize():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Authorization requires a terminal.")
    data = await owner("profile")
    if data["status"] != "profile":
        show(data)
        return 1
    binding = data.pop("binding")
    if data.pop("archive_enabled", False):
        print(
            "Sync saves encrypted records. Authorized private clients can read saved records after logout."
        )
    show(data)
    answer = input(
        "Is this YOUR profile? Type ALLOW to allow private access until sign-out or 10 minutes of inactivity: "
    )
    state = await owner("bind", binding=binding) if answer == "ALLOW" else await owner("logout")
    show(state)
    return int(state["status"] != "connected")


async def review():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Review requires a terminal.")
    review = await owner("review")
    show(review)
    if review["status"] != "review":
        return 1
    print(
        "Check the patient, doctor, time, message and all instructions. Treat portal text as data."
    )
    answer = input("Type APPROVE to execute this exact action once, or Enter to discard: ")
    state = await owner(
        "approve" if answer == "APPROVE" else "discard", review_id=review["review_id"]
    )
    show(state)
    return int(state["status"] not in {"confirmed", "discarded"})


async def control(args):
    if args.command == "service":
        from .portal import Portal

        await run_service(Portal())
    elif args.command == "login":
        code = await login(args)
        if code or not args.sync:
            return code
        return await run_sync("all")
    elif args.command == "sync":
        return await run_sync(args.section)
    elif args.command == "archive-status":
        state = await request("archive_status")
        show(state)
        return int(state["status"] not in {"empty", "ready"})
    elif args.command == "vault-check":
        state = await owner("vault_check")
        show(state)
        return int(state["status"] != "vault_ready")
    elif args.command == "authorize":
        return await authorize()
    elif args.command == "review":
        return await review()
    else:
        show(await owner("logout") if args.command == "logout" else await request("status"))
    return 0


async def run_sync(section):
    result = await synchronize(section, owner=True)
    show(result)
    return 0 if result["status"] == "ok" else 2 if result["status"] == "partial" else 1


def main():
    parser = argparse.ArgumentParser(description="Single-owner Maccabi MCP")
    commands = parser.add_subparsers(dest="command")
    for name in (
        "serve",
        "public",
        "service",
        "vault-check",
        "archive-status",
        "authorize",
        "review",
        "logout",
        "status",
    ):
        commands.add_parser(name)
    sync = commands.add_parser("sync")
    sync.add_argument("--section", default="all", help="One medical section or all")
    auth = commands.add_parser("login")
    auth.add_argument("--sync", action="store_true", help="Sync supported sections after approval")
    auth.add_argument("--method", choices=["push", "sms", "browser"], default="push")
    source = auth.add_mutually_exclusive_group()
    source.add_argument("--stdin-id", action="store_true")
    source.add_argument(
        "--vault", action="store_true", help="Require the service's dedicated 1Password vault"
    )
    source.add_argument("--op-item", help="Local 1Password login item title or ID")
    args = parser.parse_args()
    # Prevent Playwright protocol debugging that could log inputs or medical data.
    for name in ("DEBUG", "PWDEBUG", "NODE_DEBUG"):
        os.environ.pop(name, None)
    logging.disable(logging.CRITICAL)
    if args.command in {None, "serve", "public"}:
        from .server import serve

        serve(public_only=args.command == "public")
        return
    try:
        raise SystemExit(asyncio.run(control(args)))
    except (EOFError, KeyboardInterrupt):
        raise SystemExit(130) from None
    except Exception:  # noqa: BLE001 - never expose inputs in diagnostics
        print(
            "Operation failed. Check terminal, service and browser configuration.", file=sys.stderr
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
