"""Socket-activated lookup under the unprivileged public-directory account."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from directory_load import public_client

ALLOWED = {
    "search_laboratories": {"city", "page_number"},
    "laboratory_details": {"branch_key"},
    "search_doctors": {"name", "specialty", "city", "limit"},
}


async def run():
    raw = sys.stdin.buffer.readline(8193)
    if len(raw) > 8192:
        raise ValueError
    obj = json.loads(raw)
    name, args = obj["name"], obj["arguments"]
    if name not in ALLOWED or not isinstance(args, dict) or set(args) - ALLOWED[name]:
        raise ValueError
    async with public_client() as c, asyncio.timeout(135):
        response = await c.call_tool(name, args)
        if response.isError or not isinstance(response.structuredContent, dict):
            raise ValueError
        return response.structuredContent


if __name__ == "__main__":
    try:
        result = asyncio.run(run())
    except Exception:  # noqa: BLE001 - never forward internal details across this boundary
        result = {"status": "directory_unavailable"}
    print(json.dumps(result, ensure_ascii=False))
