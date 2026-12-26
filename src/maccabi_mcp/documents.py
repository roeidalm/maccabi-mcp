"""Private, immutable encrypted PDF objects. No filenames or URLs from the portal."""

import base64
import hmac
import os
import re
import secrets
from contextlib import suppress
from datetime import date, datetime

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import archive

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_CHUNK_BYTES = 96 * 1024
_AAD = b"maccabi-mcp/pdf/v1/"
_ID = b"maccabi-mcp/pdf-id/v1"


def _check_pdf(payload: bytes) -> None:
    """Check PDF framing and the final cross-reference pointer, without executing content."""
    if (
        not isinstance(payload, bytes)
        or not 0 < len(payload) <= MAX_PDF_BYTES
        or not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[ \t]*[\r\n]", payload)
    ):
        raise ValueError
    trailer = re.search(rb"[\r\n]startxref\s+(\d{1,12})\s+%%EOF\s*\Z", payload[-1024:])
    if not trailer:
        raise ValueError
    offset = int(trailer[1])
    block = payload[offset : offset + 8192]
    if re.match(rb"xref\s+\d+\s+\d+\s", block) and payload.rfind(b"trailer", offset) >= 0:
        return
    # PDF 1.5+ can use an indirect cross-reference stream instead of an xref table.
    if re.match(rb"\d+\s+\d+\s+obj\s*<<", block) and re.search(
        rb"/Type\s*/XRef\b", block.partition(b"stream")[0]
    ):
        return
    raise ValueError


def _opaque_id(payload: bytes) -> str:
    # A plain hash would let an observer test guessed documents against filenames.
    with archive._directory("CREDENTIALS_DIRECTORY") as credentials:
        master = archive._read(credentials, archive._CREDENTIAL, 32)
    if len(master) != 32:
        raise ValueError
    id_key = hmac.digest(master, _ID, "sha256")
    return hmac.digest(id_key, payload, "sha256").hex()


def _load(directory: int, cipher: AESGCM, key: str) -> bytes:
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError
    sealed = archive._read(
        directory, f"doc-{key}.enc", MAX_PDF_BYTES + archive._NONCE + archive._TAG
    )
    payload = cipher.decrypt(
        sealed[: archive._NONCE], sealed[archive._NONCE :], _AAD + bytes.fromhex(key)
    )
    _check_pdf(payload)
    return payload


def _save(directory: int, cipher: AESGCM, payload: bytes) -> str:
    _check_pdf(payload)
    key = _opaque_id(payload)
    try:
        existing = _load(directory, cipher, key)
    except FileNotFoundError:
        pass
    else:
        if existing != payload:
            raise ValueError
        return key

    nonce = secrets.token_bytes(archive._NONCE)
    sealed = nonce + cipher.encrypt(nonce, payload, _AAD + bytes.fromhex(key))
    name = f".doc-{secrets.token_hex(16)}.enc"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(sealed)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, f"doc-{key}.enc", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)
    return key


def save_pdf(payload: bytes) -> str:
    """Seal a PDF or verify its existing copy. Return only the archive-specific ID."""
    return archive._access(_save, payload)


def load_pdf(key: str) -> bytes:
    """Authenticate a bounded PDF object in memory. Never accept a filesystem path."""
    return archive._access(_load, key)


def _index() -> dict:
    # Reopen the authenticated owner snapshot on every request, including continuation
    # chunks. Old or uncommitted objects in the directory must never grant access.
    from . import records

    data = records._read()
    index = data.get("documents", {}) if data else {}
    if not isinstance(index, dict):
        raise archive.ArchiveError
    return index


def _metadata(document_id: str, item: dict) -> dict:
    from .collector import SECTIONS

    try:
        if not re.fullmatch(r"[0-9a-f]{64}", document_id) or item["section"] not in SECTIONS:
            raise ValueError
        day = item["date"]
        saved = item["saved_at"]
        if day is not None and date.fromisoformat(day).isoformat() != day:
            raise ValueError
        if not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
            saved,
        ):
            raise ValueError
        datetime.fromisoformat(saved)
    except (ValueError, KeyError, TypeError):
        raise archive.ArchiveError from None
    return {"document_id": document_id, "section": item["section"], "date": day, "saved_at": saved}


def index_pdf(account, profile, payload: bytes, section: str, day: str | None = None) -> dict:
    """Publish a sealed PDF in the verified owner's snapshot under the service write lock."""
    from . import records
    from .collector import SECTIONS

    if not archive.configured():
        return {"status": "archive_disabled"}
    if not isinstance(account, dict) or not isinstance(profile, str) or not profile.strip():
        raise records.OwnerMismatch
    data = records.check_profile(account, profile)
    try:
        if section not in SECTIONS or (
            day is not None and date.fromisoformat(day).isoformat() != day
        ):
            raise ValueError
        _check_pdf(payload)
    except (TypeError, ValueError):
        return {"status": "invalid_input"}
    index = data.get("documents", {})
    if not isinstance(index, dict):
        raise archive.ArchiveError
    # A failure after sealing can leave an unlisted encrypted object. The next
    # successful attempt verifies and reuses it before making it readable.
    key = save_pdf(payload)
    if key in index:
        _metadata(key, index[key])
        return {"status": "ok", "created": False}
    item = {"section": section, "date": day, "saved_at": records._now()}
    _metadata(key, item)
    archive.save({**data, "documents": {**index, key: item}})
    return {"status": "ok", "created": True}


def list_documents(section: str = "all", offset: int = 0, limit: int = 20) -> dict:
    """Return a page of metadata from the current archive, without opening PDFs."""
    from .collector import SECTIONS

    if not archive.configured():
        return {"status": "archive_disabled"}
    if (
        (section != "all" and section not in SECTIONS)
        or type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        return {"status": "invalid_input"}
    rows = [_metadata(key, item) for key, item in _index().items()]
    if section != "all":
        rows = [row for row in rows if row["section"] == section]
    rows.sort(key=lambda row: datetime.fromisoformat(row["saved_at"]), reverse=True)
    end = offset + limit
    return {
        "status": "ok",
        "documents": rows[offset:end],
        "next_offset": end if end < len(rows) else None,
    }


def read_document_chunk(document_id: str, offset: int = 0, size: int = MAX_CHUNK_BYTES) -> dict:
    """Return only an explicitly requested slice of an indexed, authenticated object."""
    if not archive.configured():
        return {"status": "archive_disabled"}
    if (
        not isinstance(document_id, str)
        or not re.fullmatch(r"[0-9a-f]{64}", document_id)
        or type(offset) is not int
        or not 0 <= offset < MAX_PDF_BYTES
        or type(size) is not int
        or not 1 <= size <= MAX_CHUNK_BYTES
    ):
        return {"status": "invalid_input"}
    index = _index()
    if document_id not in index:
        return {"status": "document_not_found"}
    _metadata(document_id, index[document_id])
    payload = load_pdf(document_id)
    if offset >= len(payload):
        return {"status": "invalid_input"}
    end = min(offset + size, len(payload))
    return {
        "status": "ok",
        "base64": base64.b64encode(payload[offset:end]).decode("ascii"),
        "offset": offset,
        "next_offset": end if end < len(payload) else None,
        "total_bytes": len(payload),
    }
