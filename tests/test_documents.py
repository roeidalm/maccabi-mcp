"""Synthetic in-memory PDF objects only."""

import asyncio
import base64
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

import pytest

from maccabi_mcp import archive, documents, ipc, portal, records
from maccabi_mcp.server import create_server


@pytest.fixture
def store(tmp_path, monkeypatch):
    state, credentials = tmp_path / "archive", tmp_path / "credentials"
    state.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    key = credentials / "maccabi-archive-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("MACCABI_ARCHIVE_DIR", str(state))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    return state, key


def pdf(label=b"synthetic-private-marker", *, stream=False):
    data = b"%PDF-1.7\n%" + label + b"\n"
    catalog = len(data)
    data += b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    pages = len(data)
    data += b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    offset = len(data)
    if stream:
        data += b"3 0 obj\n<</Type/XRef/Size 4/Root 1 0 R/W [1 4 2]/Length 28>>\nstream\n"
        data += b"\0\0\0\0\0\xff\xff"
        for pos in (catalog, pages, offset):
            data += b"\1" + pos.to_bytes(4, "big") + b"\0\0"
        data += b"\nendstream\nendobj\n"
    else:
        data += b"xref\n0 3\n0000000000 65535 f \n"
        for pos in (catalog, pages):
            data += f"{pos:010d} 00000 n \n".encode()
        data += b"trailer\n<< /Size 3 /Root 1 0 R >>\n"
    return data + b"startxref\n" + str(offset).encode() + b"\n%%EOF\n"


@pytest.mark.parametrize("stream", [True, False])
def test_roundtrip_and_deduplication(store, capsys, stream):
    state, secret = store
    payload = pdf(stream=stream)
    archive.save({"synthetic": 1})
    key = documents.save_pdf(payload)
    assert re.fullmatch("[a-f0-9]{64}", key)
    path = state / f"doc-{key}.enc"
    sealed = path.read_bytes()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"%PDF-" not in sealed and b"synthetic-private-marker" not in sealed
    assert secret.read_bytes() not in sealed
    assert documents.load_pdf(key) == payload
    assert documents.save_pdf(payload) == key
    assert path.read_bytes() == sealed
    assert len(list(state.iterdir())) == 2 and archive.load() == {"synthetic": 1}
    assert capsys.readouterr() == ("", "")


def test_content_ids_scoped_to_archive(store):
    _, secret = store
    key = documents.save_pdf(pdf())
    secret.write_bytes(os.urandom(32))
    with pytest.raises(archive.ArchiveError):
        documents.load_pdf(key)
    assert documents.save_pdf(pdf()) != key


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"<html>login</html>",
        b"%PDF-1.7\nhtml\n%%EOF",
        pdf()[:-3],
        pdf() + b"<html>",
        pdf().replace(b"startxref\n", b"startxref\n999"),
        pdf(stream=True).replace(b"/Type/XRef", b"/Type/Other"),
        bytearray(pdf()),
    ],
)
def test_reject_non_pdf_and_invalid_framing(store, payload):
    with pytest.raises(archive.ArchiveError):
        documents.save_pdf(payload)
    assert not list(store[0].iterdir())


def test_size_bounds_both_directions(store, monkeypatch):
    payload = pdf()
    assert documents.MAX_PDF_BYTES == 20 * 1024 * 1024
    monkeypatch.setattr(documents, "MAX_PDF_BYTES", len(payload))
    key = documents.save_pdf(payload)
    assert documents.load_pdf(key) == payload
    monkeypatch.setattr(documents, "MAX_PDF_BYTES", len(payload) - 1)
    with pytest.raises(archive.ArchiveError):
        documents.load_pdf(key)
    with pytest.raises(archive.ArchiveError):
        documents.save_pdf(payload)


@pytest.mark.parametrize("value", ["", "0" * 64, "../snapshot.enc", "F" * 64, "0" * 65, None])
def test_reject_missing_or_unsafe_id(store, value):
    with pytest.raises(archive.ArchiveError):
        documents.load_pdf(value)


@pytest.mark.parametrize("problem", ["swap", "tamper", "symlink", "mode", "directory"])
def test_never_overwrite_damaged_or_unsafe_copy(store, problem):
    state, _ = store
    key = documents.save_pdf(pdf())
    path = state / f"doc-{key}.enc"
    if problem == "swap":
        other = documents.save_pdf(pdf(b"another"))
        path.write_bytes((state / f"doc-{other}.enc").read_bytes())
    elif problem == "tamper":
        path.write_bytes(path.read_bytes()[:-1])
    elif problem == "symlink":
        path.symlink_to(path.rename(state / "other"))
    elif problem == "mode":
        path.chmod(0o644)
    else:
        state.chmod(0o755)
    before = path.read_bytes()
    with pytest.raises(archive.ArchiveError):
        documents.load_pdf(key)
    with pytest.raises(archive.ArchiveError):
        documents.save_pdf(pdf())
    assert path.read_bytes() == before


def test_failed_publish_cleans_only_sealed_tempfile(store, monkeypatch):
    state, _ = store
    key = documents.save_pdf(pdf())

    def interrupt(name, *args, **kwargs):
        assert b"private-marker" not in (state / name).read_bytes()
        raise OSError("private-marker")

    monkeypatch.setattr(documents.os, "replace", interrupt)
    with pytest.raises(archive.ArchiveError) as error:
        documents.save_pdf(pdf(b"another-private-marker"))
    assert "private-marker" not in str(error.value) and error.value.__context__ is None
    assert list(state.iterdir()) == [state / f"doc-{key}.enc"]
    assert documents.load_pdf(key) == pdf()


def indexed(payload=None):
    key = documents.save_pdf(payload or pdf())
    snapshot = {
        "format": 1,
        "profile": "private-member",
        "account": {"salt": "private-account"},
        "sections": {},
        "documents": {
            key: {
                "section": "visits",
                "date": "2024-01-30",
                "saved_at": "2025-06-01T02:03:04.123456+00:00",
                "member": "private-member",
                "path": "/private-path",
            }
        },
    }
    archive.save(snapshot)
    return key, snapshot


def test_index_pdf_first_save_and_duplicate_preserve_original_metadata(store):
    state, _ = store
    owner = records.account_binding("0" * 9)
    assert documents.index_pdf(owner, "Owner", pdf(), "labs") == {"status": "ok", "created": True}
    before = {p: p.read_bytes() for p in state.iterdir()}
    assert len(before) == 2
    assert all(
        b"Owner" not in value and b"private-marker" not in value for value in before.values()
    )
    again = documents.index_pdf(owner, "Owner", pdf(), "visits", "2024-01-02")
    assert again == {"status": "ok", "created": False}
    assert before == {p: p.read_bytes() for p in state.iterdir()}
    (result,) = documents.list_documents()["documents"]
    assert result["section"] == "labs" and result["date"] is None
    assert result["saved_at"].endswith("+00:00")
    chunk = documents.read_document_chunk(result["document_id"])
    assert base64.b64decode(chunk["base64"]) == pdf()


def test_index_pdf_preserves_other_documents_sections_and_fields(store):
    original, data = indexed()
    data["sections"]["visits"] = {"rows": [{"text": "Synthetic"}]}
    data["unrelated"] = ["synthetic"]
    archive.save(data)
    result = documents.index_pdf(
        data["account"], data["profile"], pdf(b"other"), "imaging", "2024-02-29"
    )
    assert result == {"status": "ok", "created": True}
    updated = archive.load()
    (key,) = updated["documents"].keys() - {original}
    assert documents.load_pdf(key) == pdf(b"other")
    assert updated["documents"][key]["date"] == "2024-02-29"
    updated["documents"].pop(key)
    assert updated == data


@pytest.mark.parametrize(
    "section,day,payload",
    [
        ("all", None, pdf()),
        ("labs", "2023-02-29", pdf()),
        ("visits", "2024-W06-3", pdf()),
        ("visits", 0, pdf()),
        ("labs", None, b"not a PDF"),
    ],
)
def test_invalid_input_cannot_leave_blobs_or_index(store, section, day, payload):
    owner = records.account_binding("0" * 9)
    assert documents.index_pdf(owner, "Owner", payload, section, day) == {"status": "invalid_input"}
    assert not list(store[0].iterdir())


def test_index_pdf_rejects_missing_changed_or_disabled_owner_before_write(store, monkeypatch):
    _, data = indexed()
    before = {p: p.read_bytes() for p in store[0].iterdir()}
    for owner, profile in (
        (None, "Owner"),
        (data["account"], " "),
        (data["account"], "different"),
        ({"other": True}, data["profile"]),
    ):
        with pytest.raises(records.OwnerMismatch):
            documents.index_pdf(owner, profile, pdf(b"other"), "visits")
    monkeypatch.delenv("MACCABI_ARCHIVE_DIR")
    assert documents.index_pdf(data["account"], data["profile"], pdf(), "visits") == {
        "status": "archive_disabled"
    }
    assert before == {p: p.read_bytes() for p in store[0].iterdir()}


def test_uncommitted_blob_inaccessible_until_successful_retry(store, monkeypatch):
    _, data = indexed()
    args = (data["account"], data["profile"], pdf(b"another"), "imaging")

    def failed_save(_snapshot):
        raise archive.ArchiveError

    with monkeypatch.context() as patch:
        patch.setattr(archive, "save", failed_save)
        with pytest.raises(archive.ArchiveError):
            documents.index_pdf(*args)
    assert archive.load() == data
    key = documents.save_pdf(args[2])
    assert documents.read_document_chunk(key) == {"status": "document_not_found"}
    assert documents.index_pdf(*args) == {"status": "ok", "created": True}
    assert documents.read_document_chunk(key)["status"] == "ok"


def test_broken_document_index_never_replaced(store):
    _, data = indexed()
    data["documents"] = ["unexpected"]
    archive.save(data)
    with pytest.raises(archive.ArchiveError):
        documents.index_pdf(data["account"], data["profile"], pdf(b"other"), "visits")
    assert archive.load() == data
    assert len(list(store[0].iterdir())) == 2


def test_list_documents_only_safe_metadata_with_pagination(store, monkeypatch):
    key, data = indexed()
    other = documents.save_pdf(pdf(b"other"))
    data["documents"][other] = {
        "section": "labs",
        "date": None,
        "saved_at": "2025-07-01T00:00:00Z",
    }
    archive.save(data)
    monkeypatch.setattr(documents, "load_pdf", lambda *_: pytest.fail("read PDF during listing"))
    first = documents.list_documents(limit=1)
    assert first["documents"] == [{"document_id": other, **data["documents"][other]}]
    assert first["next_offset"] == 1
    last = documents.list_documents(offset=first["next_offset"])
    assert last["next_offset"] is None
    assert last == documents.list_documents(section="visits")
    assert last["documents"] == [
        {
            "document_id": key,
            "section": "visits",
            "date": "2024-01-30",
            "saved_at": "2025-06-01T02:03:04.123456+00:00",
        }
    ]
    assert "private" not in str(last) and "base64" not in str(last)


@pytest.mark.parametrize(
    "params",
    [{"section": "../"}, {"offset": -1}, {"limit": 101}, {"limit": False}, {"offset": 1.5}],
)
def test_listing_bounds(store, params):
    assert documents.list_documents(**params) == {"status": "invalid_input"}


@pytest.mark.parametrize(
    "params",
    [
        {"offset": -1},
        {"offset": 15000},
        {"offset": True},
        {"size": 0},
        {"size": 1.5},
        {"size": 96 * 1024 + 1},
    ],
)
def test_chunk_bounds(store, params):
    key, _ = indexed()
    assert documents.read_document_chunk(key, **params) == {"status": "invalid_input"}


async def test_only_current_index_authorizes_chunks_even_with_valid_blob(store):
    key, data = indexed()
    p = portal.Portal()
    await grant(p, key)
    reply = await p.dispatch("read_document_chunk", {"document_id": key, "size": 10})
    assert reply["next_offset"] == 10
    assert base64.b64decode(reply["base64"]) == pdf()[:10]
    data["documents"].clear()
    archive.save(data)
    assert documents.load_pdf(key) == pdf()
    assert await p.dispatch("read_document_chunk", {"document_id": key, "offset": 10}) == {
        "status": "document_not_found"
    }
    assert (await p.dispatch("list_documents", {}))["documents"] == []
    assert p.page is None


@pytest.mark.parametrize(
    "field,value",
    [("section", "private"), ("date", "private"), ("saved_at", "2020-01-01/01:02:03+00:00")],
)
async def test_malformed_metadata_fails_closed(store, field, value):
    key, data = indexed()
    data["documents"][key][field] = value
    archive.save(data)
    p = portal.Portal()
    for op, params in [("list_documents", {}), ("read_document_chunk", {"document_id": key})]:
        reply = await p.dispatch(op, params)
        assert reply["status"] == "archive_unavailable"
        assert "private" not in str(reply) and "base64" not in reply


async def test_unsupported_args_and_disabled_archive(store, monkeypatch):
    key, _ = indexed()
    p = portal.Portal()
    for op, params in [
        ("list_documents", {"path": "/"}),
        ("read_document_chunk", {"document_id": key, "member": "other"}),
        ("read_document_chunk", {}),
        ("read_document_chunk", {"document_id": "../snapshot.enc"}),
    ]:
        assert await p.dispatch(op, params) == {"status": "invalid_input"}
    monkeypatch.delenv("MACCABI_ARCHIVE_DIR")
    assert documents.list_documents() == {"status": "archive_disabled"}
    assert documents.read_document_chunk(key) == {"status": "archive_disabled"}


async def test_private_mcp_chunking_over_service_socket(store, monkeypatch):
    payload = pdf(b"synthetic" * 12000)
    key, _ = indexed(payload)
    public = create_server(public_only=True)
    assert {t.name for t in await public.list_tools()} == {
        "search_doctors",
        "search_laboratories",
        "laboratory_details",
    }
    server = create_server()
    monkeypatch.delenv("MACCABI_GROUP_ACCESS", raising=False)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        monkeypatch.setattr(ipc, "PATH", Path(directory))
        service = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "maccabi_mcp.cli",
            "service",
            env={**os.environ, "MACCABI_RUN_DIR": directory},
        )
        try:
            for _ in range(100):
                if ipc.socket_path(False).is_socket():
                    break
                await asyncio.sleep(0.05)
            _, listing = await server.call_tool("list_documents", {"section": "visits"})
            assert listing["documents"][0]["document_id"] == key
            _, denied = await server.call_tool("read_document_chunk", {"document_id": key})
            assert denied["status"] == "document_approval_required" and "base64" not in denied
            assert (await ipc.request("approve_document", document_id=key))[
                "status"
            ] == "unsupported"
            review = await ipc.request("document_review", owner=True, document_id=key)
            approved = await ipc.request(
                "approve_document", owner=True, document_id=key, review_id=review["review_id"]
            )
            assert approved["status"] == "approved"
            chunks = []
            offset = 0
            while offset is not None:
                _, reply = await server.call_tool(
                    "read_document_chunk", {"document_id": key, "offset": offset}
                )
                assert set(reply) == {"status", "base64", "offset", "total_bytes", "next_offset"}
                assert reply["status"] == "ok" and reply["total_bytes"] == len(payload)
                assert reply["offset"] == offset
                chunks.append(base64.b64decode(reply["base64"], validate=True))
                offset = reply["next_offset"]
                assert len(chunks) <= 2
            assert len(chunks[0]) == 96 * 1024
            assert b"".join(chunks) == payload
            _, denied = await server.call_tool("read_document_chunk", {"document_id": key})
            assert denied["status"] == "document_approval_required"
        finally:
            if service.returncode is None:
                service.terminate()
                await asyncio.wait_for(service.wait(), 5)


async def grant(service, key):
    op = {"document_id": key}
    review = await service.dispatch("document_review", op)
    assert review["status"] == "review"
    assert "base64" not in review and "private-member" not in str(review)
    assert (await service.dispatch("read_document_chunk", op))[
        "status"
    ] == "document_approval_required"
    params = {**op, "review_id": review["review_id"]}
    assert (await service.dispatch("approve_document", params))["status"] == "approved"
    assert (await service.dispatch("approve_document", params))["status"] == "review_changed"


async def test_pdf_scope_and_revocation(store, monkeypatch):
    key, data = indexed()
    other = documents.save_pdf(pdf(b"other"))
    data["documents"][other] = data["documents"][key]
    archive.save(data)
    service = portal.Portal()
    now = 42
    monkeypatch.setattr(portal, "monotonic", lambda: now)
    params = {"document_id": key}
    await grant(service, key)
    denied = await service.dispatch("read_document_chunk", {"document_id": other})
    assert denied["status"] == "document_approval_required"
    assert "base64" not in denied
    chunk = await service.dispatch("read_document_chunk", {**params, "size": 5})
    assert chunk["next_offset"] == 5
    assert (await service.dispatch("read_document_chunk", params))["status"] == "invalid_offset"
    now += 180
    assert (await service.dispatch("read_document_chunk", {**params, "offset": 5}))[
        "status"
    ] == "document_approval_required"
    await grant(service, key)
    await service.dispatch("logout", {})
    assert (await service.dispatch("read_document_chunk", params))[
        "status"
    ] == "document_approval_required"
    await grant(service, key)
    await grant(service, other)
    assert (await service.dispatch("read_document_chunk", params))[
        "status"
    ] == "document_approval_required"
    assert (await service.dispatch("read_document_chunk", {"document_id": other}))["status"] == "ok"


async def test_document_authorization_terminal_and_exact_review(store, monkeypatch):
    from maccabi_mcp import cli

    key, _ = indexed()
    service = portal.Portal()

    async def owner(op, **args):
        return await service.dispatch(op, args)

    monkeypatch.setattr(cli, "owner", owner)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    with pytest.raises(ValueError):
        await cli.approve_document(key)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert await cli.approve_document(key) == 1
    params = {"document_id": key}
    assert (await service.dispatch("read_document_chunk", params))[
        "status"
    ] == "document_approval_required"
    monkeypatch.setattr("builtins.input", lambda _: "APPROVE")
    assert await cli.approve_document(key) == 0
    assert (await service.dispatch("read_document_chunk", params))["status"] == "ok"


async def test_pdf_access_bound_to_original_archive_member(store):
    key, data = indexed()
    service = portal.Portal()
    await grant(service, key)
    archive.save({**data, "profile": "changed"})
    params = {"document_id": key}
    denied = await service.dispatch("read_document_chunk", params)
    assert denied["status"] == "document_approval_required"
    archive.save(data)
    denied = await service.dispatch("read_document_chunk", params)
    assert denied["status"] == "document_approval_required"


async def test_pdf_owner_prompt_and_expired_review(store, monkeypatch):
    from maccabi_mcp import cli

    key, _ = indexed()
    service = portal.Portal()
    now = 1
    monkeypatch.setattr(portal, "monotonic", lambda: now)

    async def owner(op, **kwargs):
        nonlocal now
        if op == "approve_document":
            now += 181
        return await service.dispatch(op, kwargs)

    monkeypatch.setattr(cli, "owner", owner)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli, "getpass", lambda _: key)
    monkeypatch.setattr("builtins.input", lambda _: "APPROVE")
    assert await cli.approve_document(None) == 1
    denied = await service.dispatch("read_document_chunk", {"document_id": key})
    assert denied["status"] == "document_approval_required"
