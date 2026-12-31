"""Refresh only the public branch directory. No arguments, accounts or remote caller input."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path("/var/cache/maccabi-catalog")
CITY = os.environ.get("MACCABI_CATALOG_CITY", "").strip()
KEY = re.compile("[A-Fa-f0-9]{32,243}")
TOOLS = {"search_doctors", "search_laboratories", "laboratory_details"}
FRESH = 6 * 3600
PARTIAL_FRESH = 3600
EXPIRY = 24 * 3600  # The gateway rejects older snapshots.
RETRY = 15 * 60
GAP = 6
BUDGET = 25 * 60
MAX_FAILURES = 3


def publish(name, obj):
    payload = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
    if not payload or len(payload) > 4 * 1024 * 1024:
        raise ValueError("unexpected public result length")
    with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as tmp:
        tmp.write(payload)
    path = Path(tmp.name)
    try:
        path.chmod(0o644)
        path.replace(ROOT / name)
    finally:
        path.unlink(missing_ok=True)


@asynccontextmanager
async def public_client():
    spec = StdioServerParameters(command="/usr/local/bin/maccabi-mcp", args=["public"])
    with open(os.devnull, "w") as null:  # noqa: ASYNC230 - local null device
        async with stdio_client(spec, errlog=null) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            if {t.name for t in (await client.list_tools()).tools} != TOOLS:
                raise RuntimeError("expected a public-only catalog")
            yield client


async def call(client, name, arguments):
    if name not in {"search_laboratories", "laboratory_details"}:
        raise ValueError("unexpected public tool")
    async with asyncio.timeout(135):
        reply = await client.call_tool(name, arguments)
    if reply.isError or not isinstance(reply.structuredContent, dict):
        raise RuntimeError("public directory failure")
    return reply.structuredContent


def usable(name, page):
    """Only use valid, readable snapshots within the gateway's retention window."""
    path = ROOT / name
    try:
        meta = path.lstat()
        age = time.time() - meta.st_mtime
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_mode & 0o022
            or meta.st_size > 4 * 1024 * 1024
            or not 0 <= age < EXPIRY
        ):
            return None, None
        row = json.loads(path.read_bytes())
        if valid(row, page) and (not page or row.get("catalog_city") == CITY):
            return row, age
    except (ValueError, OSError, RecursionError):
        pass
    return None, None


def valid(row, page):
    if not isinstance(row, dict):
        return False
    if page:
        rows = row.get("laboratories")
        return (
            row.get("status") == "ok"
            and row.get("page_number") == page
            and not row.get("truncated")
            and type(row.get("next_page")) is bool
            and not (page == 10 and row["next_page"])
            and isinstance(rows, list)
            and 0 < len(rows) <= 10
            and all(
                isinstance(r, dict)
                and isinstance(r.get("branch_key"), str)
                and KEY.fullmatch(r["branch_key"])
                for r in rows
            )
        )
    fields = [row.get("hours"), row.get("catalog")]
    return (
        row.get("status") in ("ok", "partial")
        and all(
            isinstance(field, list) and all(isinstance(s, str) for s in field) for field in fields
        )
        and (row["status"] == "partial" or all(fields))
    )


async def refresh():
    start = time.monotonic()
    progress = {
        "status": "running",
        "pages": 0,
        "branches": 0,
        "requests": 0,
        "updated": 0,
        "cached": 0,
        "partial": 0,
        "stale": 0,
        "missing": 0,
        "deferred": 0,
        "failures": 0,
    }
    failures = 0
    next_request = start
    client = None

    def report(final=False):
        if final:
            incomplete = any(
                progress[k] for k in ("missing", "partial", "stale", "failures", "deferred")
            )
            progress["status"] = "partial" if incomplete else "ok"
        progress["checked_at"] = int(time.time())
        publish("refresh.json", progress)

    async with AsyncExitStack() as stack:

        async def item(name, *, page=None, branch=None):
            nonlocal failures, next_request, client
            saved, age = usable(name, page)
            if saved and age < (FRESH if saved["status"] == "ok" else PARTIAL_FRESH):
                progress["cached"] += 1
                if saved["status"] == "partial":
                    progress["partial"] += 1
                return saved

            # Leave an attempt marker across interruptions and failed fetches.
            # A new run can work on other missing entries without retrying this one.
            marker = ROOT / (".retry-" + hashlib.sha256(name.encode()).hexdigest())
            cooling = marker.exists() and time.time() - marker.stat().st_mtime < RETRY
            if (
                cooling
                or failures >= MAX_FAILURES
                or max(next_request, time.monotonic()) - start >= BUDGET
            ):
                progress["deferred"] += 1
            else:
                wait = next_request - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                marker.touch(mode=0o600)
                progress["requests"] += 1
                report()
                try:
                    if client is None:
                        client = await stack.enter_async_context(public_client())
                    if page:
                        data = await call(
                            client, "search_laboratories", {"city": CITY, "page_number": page}
                        )
                    else:
                        data = await call(client, "laboratory_details", {"branch_key": branch})
                    if not valid(data, page):
                        raise ValueError("Incomplete directory data")
                    if data["status"] == "partial":
                        progress["partial"] += 1
                        if saved and saved["status"] == "ok":
                            progress["stale"] += 1
                            failures = 0
                            return saved
                    if page:
                        data = dict(data, catalog_city=CITY)
                    publish(name, data)
                    marker.unlink(missing_ok=True)
                    progress["updated"] += 1
                    failures = 0
                    return data
                except Exception:  # noqa: BLE001 - never forward internal details across this boundary
                    failures += 1
                    progress["failures"] += 1
                    if client is None:
                        failures = MAX_FAILURES
                finally:
                    next_request = time.monotonic() + GAP * (2**failures)
            progress["stale" if saved else "missing"] += 1
            return saved

        report()
        keys = {}
        for page in range(1, 11):
            data = await item(f"pages-{page}.json", page=page)
            if not data:
                break
            progress["pages"] += 1
            for row in data["laboratories"]:
                key = row["branch_key"]
                keys.setdefault(key.lower(), key)
            if not data["next_page"]:
                break
        progress["branches"] = len(keys)
        for lower, original in keys.items():
            await item(f"branch-{lower}.json", branch=original)
    report(final=True)
    return progress


def main():
    if not CITY or len(sys.argv) != 1 or not ROOT.is_dir() or ROOT.is_symlink():
        raise RuntimeError("unexpected configuration")
    # Do not overlap timer and manual invocations.
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        data = asyncio.run(refresh())
        print(json.dumps(data))
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - never forward internal details across this boundary
        sys.exit(1)
