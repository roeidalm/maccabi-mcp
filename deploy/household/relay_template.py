"""Build a pinned client in memory without writing private settings into source control."""

import re
from pathlib import Path


def render_client(template: Path, host: str, port: int) -> bytes:
    labels = host.lower().split(".")
    if (
        len(labels) < 2
        or len(host) > 253
        or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in labels)
        or not 1024 <= port <= 65535
    ):
        raise ValueError("Invalid relay settings")
    data = template.read_bytes()
    marker = b"https://HOST_PLACEHOLDER:PORT_PLACEHOLDER"
    if data.count(marker) != 1:
        raise ValueError("Use the original client template")
    return data.replace(marker, f"https://{host.lower()}:{port}".encode("ascii"))
