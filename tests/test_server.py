"""MCP, operator boundaries and session expiry. No network or personal records."""

import asyncio
import json
import os
import sys
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from maccabi_mcp import cli, ipc, portal
from maccabi_mcp.server import create_server


async def test_no_authorization_or_general_browser_tools():
    tools = {t.name: t for t in await create_server().list_tools()}
    assert set(tools) == {
        "search_doctors",
        "search_laboratories",
        "laboratory_details",
        "session_status",
        "archive_status",
        "remember_medical_context",
        "recall_medical_context",
        "sync_records",
        "find_lab_results",
        "list_documents",
        "review_referrals",
        "read_document_chunk",
        "read_record",
        "list_appointments",
        "list_clinic_slots",
        "list_slots",
        "prepare_booking",
        "prepare_message",
        "prepare_cancellation",
        "action_status",
    }
    public = create_server(public_only=True)
    assert {t.name for t in await public.list_tools()} == {
        "search_doctors",
        "search_laboratories",
        "laboratory_details",
    }
    assert "session_status" not in public.instructions
    assert "1Password" not in public.instructions
    for name, tool in tools.items():
        assert tool.annotations.readOnlyHint is not (
            name.startswith("prepare_") or name in {"sync_records", "remember_medical_context"}
        )
        assert tool.outputSchema["type"] == "object"
        assert not set(tool.inputSchema["properties"]) & {"file", "url", "password", "otp", "token"}


@pytest.mark.parametrize("public_only", [True, False])
async def test_directory_runs_without_owner_service(monkeypatch, tmp_path, public_only):
    monkeypatch.setattr(ipc, "PATH", tmp_path / "missing")
    search = AsyncMock(return_value={"status": "ok", "doctors": []})
    monkeypatch.setattr("maccabi_mcp.directory.search_doctors", search)
    server = create_server(public_only=public_only)
    _, result = await server.call_tool("search_doctors", {"specialty": "משפחה", "limit": 2})
    assert result == {"status": "ok", "doctors": []}
    search.assert_awaited_once_with(name="", specialty="משפחה", city="", limit=2)


async def test_stdio_end_to_end(tmp_path):
    path = tmp_path / "synthetic.csv"
    path.write_text("name,date,value\nB12,2024-01-02,200\nB12,2025-01-02,250\n")
    path.chmod(0o600)
    tmp_path.chmod(0o700)
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "maccabi_mcp.cli", "serve"],
        env={
            "MACCABI_RUN_DIR": str(tmp_path / "missing"),
            "MACCABI_LABS_FILE": str(path),
            "MACCABI_ALLOW_LABS_FILE": "1",
        },
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        result = await client.call_tool(
            "find_lab_results", {"query": "ויטמין בי 12", "source": "file"}
        )
        assert result.structuredContent["latest"]["date"] == "2025-01-02"
        assert "value" not in result.structuredContent["latest"]
        status = await client.call_tool("session_status", {})
        assert status.structuredContent["status"] == "service_unavailable"


@pytest.fixture
async def daemon(monkeypatch):
    import tempfile

    monkeypatch.delenv("MACCABI_GROUP_ACCESS", raising=False)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        monkeypatch.setattr(ipc, "PATH", Path(directory))
        process = await asyncio.create_subprocess_exec(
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
            assert ipc.socket_path(False).is_socket()
            yield
        finally:
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 5)


async def test_socket_boundaries(daemon):
    assert {p.name for p in ipc.PATH.iterdir() if p.is_socket()} == {"owner.sock", "tools.sock"}
    for op in ("labs", "record", "message", "book", "appointments"):
        assert (await ipc.request(op))["status"] == "login_required"
    assert (await ipc.request("approve"))["status"] == "unsupported"
    assert (await ipc.request("review_referrals"))["status"] == "archive_disabled"
    assert (await ipc.request("review_referrals", file="ignored"))["status"] == "invalid_input"
    assert (await ipc.request("review_referrals", owner=True))["status"] == "unsupported"
    assert (await ipc.request("logout", owner=True))["status"] == "closed"
    for target, op in (
        ("tools.sock", "approve"),
        ("tools.sock", "approve_document"),
        ("tools.sock", "document_review"),
        ("owner.sock", "labs"),
        ("tools.sock", "login"),
    ):
        path = ipc.PATH / target
        assert path.stat().st_mode & 0o077 == 0
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(ipc.encode({"op": op, "params": {}}))
        await writer.drain()
        reply = json.loads(await reader.readline())
        assert reply["status"] == "invalid_request"
        writer.close()
        await writer.wait_closed()


async def test_review_referrals_uses_archive_when_disconnected(monkeypatch):
    from maccabi_mcp import referrals, server

    session = portal.Portal()
    sent = []

    async def dispatch(operation, **arguments):
        return await session.dispatch(operation, arguments)

    def review(**kwargs):
        sent.append(kwargs)
        return {"status": "empty"}

    monkeypatch.setattr(server, "request", dispatch)
    monkeypatch.setattr(referrals, "review_referrals", review)
    args = {"offset": 4, "limit": 2, "as_of": "2030-02-01"}
    _, result = await create_server().call_tool("review_referrals", args)
    assert sent == [args]
    assert result == {"status": "empty"}
    assert session.session_info()["status"] == "login_required"


async def test_session_review_lifecycle(monkeypatch):
    p = portal.Portal()
    p.verify = AsyncMock(return_value=True)
    p.active = True
    p.profile = "Synthetic profile"
    p.deadline = monotonic() + 120
    p.screen = AsyncMock(return_value=None)
    item = portal.actions.PreparedAction(
        {"review": "synthetic-private-panel", "action": "message"}, None, None, [], "message"
    )
    commit = AsyncMock(return_value={"status": "confirmed"})
    monkeypatch.setattr(item, "commit", commit)
    monkeypatch.setattr(portal.actions, "prepare_message", AsyncMock(return_value=item))
    result = await p.dispatch("message", {})
    assert "synthetic-private-panel" not in str(result)
    assert (await p.dispatch("labs", {}))["status"] == "review_in_progress"
    assert (await p.dispatch("review", {}))["preview"] == item.preview
    assert (await p.dispatch("approve", {"review_id": "wrong"}))["status"] == "review_changed"
    commit.assert_not_called()
    params = {"review_id": result["review_id"]}
    assert (await p.dispatch("approve", params))["status"] == "confirmed"
    assert (await p.dispatch("approve", params))["status"] == "no_pending_review"
    assert (await p.dispatch("outcome", params))["status"] == "confirmed"
    commit.assert_awaited_once()
    p.verify.return_value = False
    assert (await p.dispatch("status", {}))["status"] == "login_required"
    assert p.profile is None and p.last is None


async def test_expiry_and_fail_closed_binding():
    p = portal.Portal()
    p.verify = AsyncMock(return_value=True)
    p.binding = "temporary"
    assert (await p.dispatch("bind", {"binding": "other"}))["status"] == "profile_changed"
    assert not p.active
    assert (await p.dispatch("bind", {"binding": "temporary"}))["status"] == "connected"
    p.pending = ("example", None, monotonic() - 1)
    assert (await p.dispatch("approve", {"review_id": "example"}))["status"] == "no_pending_review"
    assert (await p.dispatch("outcome", {"review_id": "example"}))["status"] == "expired"
    p.page = object()
    p.playwright = AsyncMock()
    p.deadline = monotonic() - 1
    await p.expire()
    assert p.page is None and not p.active


def test_terminal_cannot_render_control_characters(capsys):
    cli.show({"review": "ok\x1b[2J\u202ereverse"})
    text = capsys.readouterr().out
    assert "\x1b" not in text and "\u202e" not in text


async def test_document_sync_is_owner_only_and_never_picks_a_live_slot(monkeypatch):
    service = portal.Portal()
    for op in ("save_lab_report", "save_attachment"):
        assert op in ipc.OWNER and op not in ipc.TOOLS
        assert await ipc.request(op) == {"status": "unsupported"}
        assert (await service.dispatch(op, {}))["status"] == "login_required"
    service.active = service.dashboard = True
    service.verify = AsyncMock(return_value=True)
    service.deadline = monotonic() + 120
    service.pending = ("review", object(), service.deadline)
    for op in ("save_lab_report", "save_attachment", "clinic_slots"):
        assert (await service.dispatch(op, {}))["status"] == "review_in_progress"
    service.pending = None
    for op in ("save_lab_report", "save_attachment", "clinic_slots"):
        assert (await service.dispatch(op, {"url": "bad"}))["status"] == "invalid_input"
    client = create_server()
    forward = AsyncMock(return_value={"status": "login_required"})
    monkeypatch.setattr("maccabi_mcp.server.request", forward)
    args = {"doctor_key": "AB" * 32, "doctor": "דוגמה בדיקה"}
    _, response = await client.call_tool("list_clinic_slots", args)
    assert response["status"] == "login_required"
    forward.assert_awaited_once_with("clinic_slots", **args)


async def test_attachment_resume_and_skips(monkeypatch):
    owner = AsyncMock(
        side_effect=[
            {"status": "ok", "created": True, "total": 3},
            {"status": "login_required"},
            {"status": "no_attachment", "total": 2},
        ]
    )
    show = []
    monkeypatch.setattr(cli, "owner", owner)
    monkeypatch.setattr(cli, "show", show.append)
    assert await cli.run_attachments("visits", 0) == 1
    assert show[-1] == {"status": "login_required", "resume_from": 1, "saved": 1}
    assert await cli.run_attachments("visits", show[-1]["resume_from"]) == 2
    assert show[-1]["skipped"] == 1 and show[-1]["status"] == "partial"


async def test_export_private_file_opt_in(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.csv"
    tmp_path.chmod(0o700)
    path.write_text("name,date,value\nB12,2024-01-02,200\n")
    path.chmod(0o600)
    monkeypatch.setenv("MACCABI_LABS_FILE", str(path))
    monkeypatch.delenv("MACCABI_GROUP_ACCESS", raising=False)
    monkeypatch.delenv("MACCABI_ALLOW_LABS_FILE", raising=False)
    instance = create_server()

    async def status():
        _, result = await instance.call_tool("find_lab_results", {"query": "B12", "source": "file"})
        return result["status"]

    assert await status() == "no_file_configured"
    monkeypatch.setenv("MACCABI_ALLOW_LABS_FILE", "1")
    assert await status() == "ok"
    monkeypatch.setenv("MACCABI_GROUP_ACCESS", "1")
    assert await status() == "no_file_configured"
    monkeypatch.delenv("MACCABI_GROUP_ACCESS")
    path.chmod(0o644)
    assert await status() == "no_file_configured"
    path.chmod(0o600)
    link = tmp_path / "other.csv"
    link.symlink_to(path)
    monkeypatch.setenv("MACCABI_LABS_FILE", str(link))
    assert await status() == "no_file_configured"
