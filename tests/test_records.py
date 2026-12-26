"""Synthetic end-to-end exercises of synchronization and offline retrieval."""

import asyncio
import os
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from maccabi_mcp import archive, cli, collector, ipc, portal, records, vault
from maccabi_mcp.server import create_server

IDENT = "0" * 9
MARKER = "synthetic-private-patient"
TEST = """
<table><tr><th>שם הבדיקה</th><th>תאריך</th><th>תוצאה</th><th>יחידות</th></tr>
<tr><td>B12</td><td>15/01/2024</td><td>237</td><td>pmol/L</td></tr></table>
"""
SAMPLE = {"pages": 1, "truncated": False, "rows": [TEST]}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    folder = tmp_path / "archive"
    creds = tmp_path / "credentials"
    for directory in (folder, creds):
        directory.mkdir(mode=0o700)
    key = creds / "maccabi-archive-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o400)
    monkeypatch.setenv("MACCABI_ARCHIVE_DIR", str(folder))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    return folder / "snapshot.enc"


@pytest.fixture
def signed(storage, monkeypatch):
    service = portal.Portal()
    service.profile = MARKER
    service.account = records.account_binding(IDENT)
    service.active = True
    service.deadline = portal.monotonic() + 600
    service.verify = AsyncMock(return_value=True)
    monkeypatch.setattr(collector, "collect", AsyncMock(return_value=SAMPLE))
    return service


async def test_offline_status_and_empty_never_initiate_signin(signed, storage):
    signed.verify.side_effect = AssertionError("unexpected browser call")
    assert (await signed.dispatch("archive_status", {}))["status"] == "empty"
    for op, params in [
        ("labs", {"query": "test"}),
        ("record", {"section": "vaccines"}),
        ("appointments", {}),
    ]:
        assert (await signed.dispatch(op, params))["status"] == "not_synced"
    signed.verify.assert_not_awaited()
    assert not storage.exists()


async def test_labs_offline_after_restart_and_no_sensitive_status(
    signed, storage, monkeypatch, capsys
):
    report = await signed.dispatch("sync", {"section": "labs"})
    assert report["status"] == "ok" and report["stored_rows"] == 1
    assert "B12" not in str(report) and MARKER not in str(report)
    raw = storage.read_bytes()
    assert b"B12" not in raw and MARKER.encode() not in raw
    data = archive.load()
    assert IDENT not in str(data) and "<table" not in str(data)
    await signed.close()
    service = portal.Portal()
    monkeypatch.setattr(vault, "read_identifier", AsyncMock(side_effect=AssertionError))
    service.login = service.verify = AsyncMock(side_effect=AssertionError)
    result = await service.dispatch("labs", {"query": "ויטמין בי 12"})
    assert result["latest"]["date"] == "2024-01-15" and "value" not in result["latest"]
    assert result["snapshot"]["synced_at"] == report["synced_at"]
    assert result["latest"]["last_seen_at"] == report["synced_at"]
    assert (await service.dispatch("labs", {"query": "B12", "include_values": True}))["latest"][
        "value"
    ] == "237"
    assert (await service.dispatch("labs", {"query": "B12", "source": "portal"}))[
        "status"
    ] == "login_required"
    assert (await service.dispatch("sync", {"section": "labs"}))["status"] == "login_required"
    for op in ("message", "book", "cancel", "slots"):
        assert (await service.dispatch(op, {}))["status"] == "login_required"
    vault.read_identifier.assert_not_awaited()
    assert capsys.readouterr() == ("", "")


async def test_changed_account_and_profile_are_rejected_before_write(signed, storage):
    await signed.dispatch("sync", {"section": "labs"})
    first = storage.read_bytes()
    with pytest.raises(records.OwnerMismatch):
        records.account_binding("1" + "0" * 8)
    assert records.account_binding(IDENT) == signed.account
    signed.profile = "different"
    assert (await signed.dispatch("sync", {"section": "labs"}))[
        "status"
    ] == "archive_owner_mismatch"
    assert not signed.active and storage.read_bytes() == first
    assert collector.collect.await_count == 1


async def test_reject_profile_change_mid_read(signed):
    signed.verify.side_effect = [True, False]
    result = await signed.dispatch("sync", {"section": "labs"})
    assert result["status"] == "login_required" and not signed.active
    assert "B12" not in str(archive.load())
    assert records.status()["status"] == "empty"


async def test_damaged_archive_never_falls_back_to_live(signed, storage):
    storage.write_bytes(b"synthetic-corruption")
    for op in ("archive_status", "sync", "labs"):
        result = await signed.dispatch(op, {"section": "labs"})
        assert result["status"] == "archive_unavailable" and "corruption" not in str(result)
    assert storage.read_bytes() == b"synthetic-corruption"
    collector.collect.assert_not_awaited()


async def test_history_dedup_and_preserve_on_partial_failure(signed):
    sync = {"section": "labs"}
    await signed.dispatch("sync", sync)
    await signed.dispatch("sync", sync)
    collector.collect.return_value = {
        **SAMPLE,
        "truncated": True,
        "rows": [TEST.replace("2024", "2025")],
    }
    report = await signed.dispatch("sync", sync)
    assert report["stored_rows"] == 2 and report["status"] == "limited"
    collector.collect.side_effect = portal.PortalError("synthetic-private-error")
    failed = await signed.dispatch("sync", sync)
    assert failed["status"] == "unreadable"
    assert "synthetic-private-error" not in str(archive.load())
    result = await signed.dispatch("labs", {"query": "B12"})
    assert result["count"] == 2 and result["latest"]["date"] == "2025-01-15"
    assert result["snapshot"]["synced_at"] == report["synced_at"]
    assert result["snapshot"]["last_attempt"] == "unreadable"
    assert result["snapshot"]["limited"] is True
    result = await signed.dispatch("labs", {"query": "B12", "date_to": "2024-01-31"})
    assert result["latest"]["date"] == "2024-01-15"


async def test_mutable_current_and_historical_are_distinct(signed):
    query = {"section": "prescriptions"}
    collector.collect.return_value = {**SAMPLE, "rows": ["A", "B"]}
    first = await signed.dispatch("sync", query)
    collector.collect.return_value = {**SAMPLE, "rows": ["C", "B"]}
    await signed.dispatch("sync", query)
    now = await signed.dispatch("record", query)
    assert now["rows"] == ["C", "B"]
    history = await signed.dispatch("record", {**query, "history": True, "offset": 2})
    assert history["rows"] == ["A"] and history["last_seen_at"] == [first["synced_at"]]
    assert (await signed.dispatch("record", {**query, "limit": 1}))["next_offset"] == 1
    assert (await signed.dispatch("record", {**query, "contains": "C"}))["rows"] == ["C"]
    assert (await signed.dispatch("record", {**query, "offset": -1}))["status"] == "invalid_filter"


async def test_structured_appointments_and_confirmed_empty(signed):
    sample = {"date": "2024-03-05", "time": "09:00", "details": "Synthetic"}
    collector.collect.return_value = {**SAMPLE, "rows": ["Synthetic"], "appointments": [sample]}
    await signed.dispatch("sync", {"section": "appointments"})
    assert (await signed.dispatch("appointments", {}))["appointments"] == [sample]
    collector.collect.return_value = {**SAMPLE, "rows": [], "appointments": []}
    await signed.dispatch("sync", {"section": "appointments"})
    assert (await signed.dispatch("appointments", {}))["appointments"] == []
    assert (await signed.dispatch("record", {"section": "appointments", "history": True}))[
        "rows"
    ] == ["Synthetic"]


async def test_permission_notice_never_reports_zero_appointments(signed):
    params = {"section": "appointments"}
    collector.collect.return_value = {**SAMPLE, "rows": ["Older example"]}
    await signed.dispatch("sync", params)
    notice = {"rows": [], "pages": 1, "truncated": True, "observed_empty": "appointments"}
    collector.collect.return_value = notice
    report = await signed.dispatch("sync", params)
    assert report["status"] == "limited" and report["stored_rows"] == 1
    assert "could not be verified" in report["empty_scope"]
    assert "appointments" not in archive.load()["sections"]["appointments"]
    for op, query in (("appointments", {}), ("record", params)):
        result = await signed.dispatch(op, query)
        assert result["status"] == "unverified" and "Maccabi" in result["instruction"]
        assert "appointments" not in result and "rows" not in result
    assert records.query("record", {**params, "history": True})["rows"] == ["Older example"]
    collector.collect.return_value = {**notice, "appointments": []}
    assert (await signed.dispatch("sync", params))["status"] == "unreadable"
    assert records.query("appointments", {})["status"] == "unverified"


@pytest.mark.parametrize("section", ["allergies", "prescriptions", "commitments", "reimbursements"])
async def test_verified_empty_preserves_older_rows_and_limits_scope(signed, section):
    params = {"section": section}
    collector.collect.return_value = {**SAMPLE, "rows": ["Older example"]}
    await signed.dispatch("sync", params)
    collector.collect.return_value = {
        "rows": [],
        "pages": 1,
        "truncated": True,
        "observed_empty": section,
    }
    receipt = await signed.dispatch("sync", params)
    assert receipt["status"] == "limited" and receipt["rows_in_last_sync"] == 0
    assert receipt["stored_rows"] == 1 and receipt["empty_scope"] == records.EMPTY_SCOPES[section]
    if section in {"commitments", "reimbursements"}:
        assert "last year" in receipt["empty_scope"]
    status = records.status()["sections"][section]
    assert status["empty_scope"] == receipt["empty_scope"]
    current = records.query("record", params)
    assert current["status"] == "no_match" and current["rows"] == []
    assert current["empty_scope"] == current["snapshot"]["empty_scope"] == status["empty_scope"]
    assert records.query("record", {**params, "history": True})["rows"] == ["Older example"]
    collector.collect.return_value = {**SAMPLE, "rows": ["New example"]}
    await signed.dispatch("sync", params)
    assert "empty_scope" not in records.status()["sections"][section]
    assert "empty_scope" not in records.query("record", params)


async def test_unknown_or_mismatched_empty_markers_never_replace_data(signed):
    for section, marker in (
        ("visits", "visits"),
        ("prescriptions", "allergies"),
        ("commitments", "reimbursements"),
        ("allergies", None),
    ):
        params = {"section": section}
        collector.collect.return_value = {**SAMPLE, "rows": ["Existing"]}
        await signed.dispatch("sync", params)
        collector.collect.return_value = {**SAMPLE, "rows": [], "observed_empty": marker}
        assert (await signed.dispatch("sync", params))["status"] == "unreadable"
        assert records.query("record", params)["rows"] == ["Existing"]


async def test_no_action_sync_or_interference_during_review(signed, storage):
    for section in ("book", "message", "schedule", "cancel", "profile", "../../anything"):
        assert (await signed.dispatch("sync", {"section": section}))[
            "status"
        ] == "unsupported_section"
    signed.pending = ("example", None, portal.monotonic() + 30)
    assert (await signed.dispatch("sync", {"section": "visits"}))["status"] == "review_in_progress"
    assert not storage.exists()
    collector.collect.assert_not_awaited()


async def test_failed_update_does_not_renew_or_leak(signed):
    clock = signed.deadline
    collector.collect.side_effect = TimeoutError(MARKER)
    result = await signed.dispatch("sync", {"section": "labs"})
    assert result["status"] == "read_failed" and MARKER not in str(result)
    assert signed.deadline == clock


async def test_sync_batch_stops_on_signout(monkeypatch):
    stub = AsyncMock(
        side_effect=[{"status": "ok"}, {"status": "unreadable"}, {"status": "login_required"}]
    )
    monkeypatch.setattr(ipc, "request", stub)
    result = await ipc.synchronize()
    assert result["status"] == "login_required" and len(result["sections"]) == 2
    assert len(result["remaining"]) == len(collector.SECTIONS) - 2
    assert stub.await_count == 3


async def test_explicit_login_and_sync_cli(monkeypatch):
    monkeypatch.setattr(cli, "login", AsyncMock(return_value=0))
    monkeypatch.setattr(cli, "synchronize", AsyncMock(return_value={"status": "partial"}))
    assert await cli.control(Mock(command="login", sync=True)) == 2
    cli.synchronize.assert_awaited_once_with("all", owner=True)
    cli.login.return_value = 1
    assert await cli.control(Mock(command="login", sync=True)) == 1
    assert cli.synchronize.await_count == 1


async def test_full_private_mcp_sync_and_offline_client(signed, monkeypatch):
    async def collect_example(p, section):
        if section == "labs":
            return SAMPLE
        if section == "allergies":
            raise portal.PortalError("section_unverified")
        return {**SAMPLE, "rows": ["Synthetic " + section]}

    collector.collect.side_effect = collect_example
    assert set(collector.SECTIONS) == set(portal.SECTIONS) - {"message", "schedule"}
    assert "sync_records" not in {
        tool.name for tool in await create_server(public_only=True).list_tools()
    }
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        monkeypatch.setattr(ipc, "PATH", Path(temp))
        monkeypatch.delenv("MACCABI_GROUP_ACCESS", raising=False)
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *_: None)
        mask = os.umask(0o077)
        service = asyncio.create_task(ipc.run_service(signed))
        try:
            for _ in range(150):
                if ipc.socket_path(False).is_socket():
                    break
                await asyncio.sleep(0.01)
            spec = StdioServerParameters(
                command=sys.executable,
                args=["-m", "maccabi_mcp.cli", "serve"],
                env={"MACCABI_RUN_DIR": temp},
            )
            async with stdio_client(spec) as (r, w), ClientSession(r, w) as client:
                await client.initialize()
                obj = (await client.call_tool("sync_records", {})).structuredContent
                assert obj["status"] == "partial" and obj["updated"] == 12
                assert MARKER not in str(obj) and "B12" not in str(obj)
            await ipc.request("logout", owner=True)
            async with stdio_client(spec) as (r, w), ClientSession(r, w) as client:
                await client.initialize()
                result = (
                    await client.call_tool("read_record", {"section": "visits"})
                ).structuredContent
                assert result["source"] == "encrypted_archive" and result["rows"] == [
                    "Synthetic visits"
                ]
                result = (
                    await client.call_tool("find_lab_results", {"query": "B12"})
                ).structuredContent
                assert result["latest"]["date"] == "2024-01-15"
                result = (
                    await client.call_tool("sync_records", {"section": "labs"})
                ).structuredContent
                assert result["status"] == "login_required"
        finally:
            service.cancel()
            with suppress(asyncio.CancelledError):
                await service
            os.umask(mask)
