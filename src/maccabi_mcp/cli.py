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


async def approve_document(document_id: str | None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("A private terminal is required for document approval.")
    if document_id is None:
        document_id = getpass("Document ID from list_documents (hidden): ").strip()
    review = await owner("document_review", document_id=document_id)
    if review["status"] != "review":
        show(review)
        return 1
    review_id = review.pop("review_id")
    show(review)
    print(
        "This grants any connected private client one sequential read of this original PDF "
        "for up to 180 seconds. Contents may identify the patient and reach the client's model."
    )
    if input("Type APPROVE to allow this document, or Enter to decline: ") != "APPROVE":
        show({"status": "declined"})
        return 1
    result = await owner("approve_document", document_id=document_id, review_id=review_id)
    show(result)
    return int(result["status"] != "approved")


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
    elif args.command == "sync-history":
        return await run_history(args.start)
    elif args.command == "sync-report":
        result = await owner("save_lab_report")
        show(result)
        return 0 if result["status"] == "ok" else 1
    elif args.command == "sync-attachments":
        return await run_attachments(args.section, args.start)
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
    elif args.command == "approve-document":
        return await approve_document(args.document_id)
    else:
        show(await owner("logout") if args.command == "logout" else await request("status"))
    return 0


async def run_sync(section):
    result = await synchronize(section, owner=True)
    show(result)
    return 0 if result["status"] == "ok" else 2 if result["status"] == "partial" else 1


async def run_attachments(section, start):
    """Keep each verified attachment even when the next portal read fails."""
    if not 0 <= start < 100:
        show({"status": "invalid_index"})
        return 1
    created = saved = skipped = 0
    index = start
    while index < 100:
        step = await owner("save_attachment", section=section, index=index)
        if step["status"] not in {"ok", "no_attachment"}:
            show({"status": step["status"], "resume_from": index, "saved": saved})
            return 1
        if step["status"] == "ok":
            created += int(step["created"])
            saved += 1
        else:
            skipped += 1
        index += 1
        last = index >= step["total"] or index == 100
        show(
            {
                "status": "partial" if last else "in_progress",
                "saved": saved,
                "created": created,
                "skipped": skipped,
                "resume_from": None if last else index,
                "coverage": "Visible supported PDF cards only. Some files may be missing.",
            }
        )
        if last:
            break
        await asyncio.sleep(0.3)
    return 2


async def run_history(start):
    """Run separate owner requests so earlier comparisons survive interruption."""
    if start < 0:
        show({"status": "invalid_index"})
        return 1
    total = None
    index = start
    compared = 0
    while total is None or index < total:
        step = await owner("history_step", index=index)
        if step["status"] != "limited":
            show({"status": step["status"], "resume_from": index, "processed": index - start})
            return 1
        if total is not None and step["total"] != total:
            show({"status": "history_changed", "resume_from": 0})
            return 1
        total = step["total"]
        compared += int(step["compared"])
        index += 1
        if index == total or (index - start) % 5 == 0:
            show(
                {
                    "status": "partial" if index == total else "in_progress",
                    "total": total,
                    "processed": index - start,
                    "compared": compared,
                    "stored_rows": step["stored_rows"],
                    "resume_from": None if index == total else index,
                    "coverage": "Visible comparisons only. Older results may be missing.",
                }
            )
        if index < total:
            await asyncio.sleep(0.3)
    return 2


def main():
    parser = argparse.ArgumentParser(description="Single-owner Maccabi MCP")
    commands = parser.add_subparsers(dest="command")
    for name in (
        "serve",
        "public",
        "service",
        "vault-check",
        "archive-status",
        "sync-report",
        "authorize",
        "review",
        "logout",
        "status",
    ):
        commands.add_parser(name)
    document = commands.add_parser("approve-document", help="Approve one saved PDF read")
    document.add_argument("document_id", nargs="?", help="Omit to paste the ID privately")
    sync = commands.add_parser("sync")
    sync.add_argument("--section", default="all", help="One medical section or all")
    files = commands.add_parser("sync-attachments", help="Save supported PDFs from visible records")
    files.add_argument(
        "--section", required=True, choices=["referrals", "certificates", "imaging", "visits"]
    )
    files.add_argument("--start", type=int, default=0, help="Zero-based resume index")
    history = commands.add_parser("sync-history", help="Save visible laboratory comparisons")
    history.add_argument(
        "--start", "--start-index", type=int, default=0, help="Zero-based resume index"
    )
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
