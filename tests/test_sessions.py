"""Session reuse and expiry, using only synthetic profiles and inert pages."""

import asyncio
import os
import sys
import tempfile
from argparse import Namespace
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from maccabi_mcp import cli, ipc, portal, vault


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=100.0)
    monkeypatch.setattr(portal, "monotonic", now)
    return now


def approved():
    p = portal.Portal()
    p.active = True
    p.deadline = portal.monotonic() + portal.IDLE_SECONDS
    p.verify = AsyncMock(return_value=True)
    p.private = AsyncMock(return_value={"status": "ok", "rows": ["example"]})
    return p


async def test_success_resets_inactivity_not_status_or_failures(clock):
    p = approved()
    clock.return_value += 590
    assert (await p.dispatch("status", {}))["local_idle_seconds_remaining"] == 10
    await p.dispatch("outcome", {"review_id": "sample"})
    assert (await p.dispatch("status", {}))["local_idle_seconds_remaining"] == 10
    await p.dispatch("record", {})
    clock.return_value += 590
    assert (await p.dispatch("status", {}))["local_idle_seconds_remaining"] == 10
    p.private.return_value = {"status": "unsupported_layout"}
    await p.dispatch("record", {})
    clock.return_value += 10
    assert (await p.dispatch("status", {}))["status"] == "login_required"
    assert not p.active


async def test_expiry_while_fetching_disallows_result(clock):
    p = approved()

    async def slow(*_args):
        clock.return_value += 601
        return {"status": "ok", "private": "sensitive data"}

    p.private.side_effect = slow
    result = await p.dispatch("record", {})
    assert "private" not in result and result["status"] == "login_required"


async def test_login_is_idempotent_and_does_not_renew(clock, monkeypatch):
    p = approved()
    lookup = AsyncMock()
    monkeypatch.setattr(vault, "read_identifier", lookup)
    p.login = AsyncMock()
    p.pending = ("pending", object(), clock() + 90)
    clock.return_value += 1
    result = await p.dispatch("login", {"method": "push", "ident": None})
    assert result["status"] == "connected" and result["pending"]
    assert result["local_idle_seconds_remaining"] == 599
    lookup.assert_not_awaited()
    p.login.assert_not_awaited()


async def test_profile_change_drops_previous_session_and_review(clock):
    p = approved()
    p.pending = ("review", object(), clock() + 180)
    p.verify.return_value = False
    assert (await p.dispatch("approve", {"review_id": "review"}))["status"] == "login_required"
    assert p.pending is None


async def test_auth_redirect_fails_closed(clock):
    p = approved()
    p.private.side_effect = portal.PortalError("profile_unverified")
    assert (await p.dispatch("labs", {}))["status"] == "login_required"
    assert not p.active


async def test_pending_phone_does_not_receive_duplicate_push(clock, monkeypatch):
    p = portal.Portal()
    p.page = Mock()
    p.page.is_closed.return_value = False
    p.deadline = clock() + 120
    p.login = AsyncMock()
    lookup = AsyncMock()
    monkeypatch.setattr(vault, "read_identifier", lookup)
    assert (await p.dispatch("login", {"method": "push", "ident": None}))[
        "status"
    ] == "login_in_progress"
    assert (await p.dispatch("appointments", {}))["status"] == "login_in_progress"
    p.binding = "test"
    assert (await p.dispatch("appointments", {}))["status"] == "profile_review_required"
    p.login.assert_not_awaited()
    lookup.assert_not_awaited()


async def test_waits_for_late_profile_marker_without_new_navigation(clock, monkeypatch):
    p = portal.Portal()
    p.page = Mock(url=portal.HOME)
    p.page.is_closed.return_value = False
    p.deadline = clock() + 180
    monkeypatch.setattr(portal, "active_profile", AsyncMock(side_effect=[None, "Example"]))
    assert (await p.wait_for_profile())["status"] == "profile_review_required"
    assert p.profile == "Example" and not p.active
    clock.return_value += 60
    await p.wait_for_profile()
    assert p.deadline == clock() + 60
    p.page.goto.assert_not_called()
    p.page.reload.assert_not_called()


@pytest.mark.parametrize("state", ["connected", "login_in_progress", "service_unavailable"])
async def test_cli_checks_before_accessing_identifier(monkeypatch, state):
    owner = AsyncMock(return_value={"status": state})
    access = Mock(side_effect=AssertionError("read credential"))
    monkeypatch.setattr(cli, "owner", owner)
    monkeypatch.setattr(cli, "read_id", access)
    await cli.login(Namespace())
    owner.assert_awaited_once_with("status")
    access.assert_not_called()


async def test_cli_defers_to_host_vault(monkeypatch):
    owner = AsyncMock(
        side_effect=[
            {"status": "login_required", "vault_configured": True},
            {"status": "vault_unavailable"},
        ]
    )
    monkeypatch.setattr(cli, "owner", owner)
    monkeypatch.setattr(cli, "read_id", Mock(side_effect=AssertionError("local lookup")))
    assert await cli.login(Namespace(vault=False, stdin_id=False, op_item=None, method="push")) == 1
    assert owner.await_args_list == [call("status"), call("login", ident=None, method="push")]


async def test_vault_can_only_be_used_by_owner(monkeypatch, capsys):
    p = portal.Portal()
    lookup = AsyncMock(return_value="0" * 9)
    monkeypatch.setattr(vault, "read_identifier", lookup)
    monkeypatch.setattr(vault, "configured", lambda: True)
    p.login = AsyncMock(return_value={"status": "approve_on_phone"})
    state = await p.dispatch("status", {})
    assert state["vault_configured"]
    lookup.assert_not_awaited()
    assert (await ipc.request("login", method="push", ident=None))["status"] == "unsupported"
    reply = await p.dispatch("login", {"method": "push", "ident": None})
    assert reply == {"status": "approve_on_phone"}
    p.login.assert_awaited_once_with("0" * 9, "push")
    assert capsys.readouterr() == ("", "")


async def test_two_real_stdio_clients_reuse_one_approved_service(monkeypatch, clock):
    p = approved()
    p.login = AsyncMock()
    p.private.return_value = {"status": "ok", "matches": []}
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        monkeypatch.setattr(ipc, "PATH", Path(temp))
        monkeypatch.delenv("MACCABI_GROUP_ACCESS", raising=False)
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *_: None)
        mask = os.umask(0o077)
        service = asyncio.create_task(ipc.run_service(p))
        try:
            for _ in range(100):
                if ipc.socket_path(False).is_socket():
                    break
                await asyncio.sleep(0.01)
            spec = StdioServerParameters(
                command=sys.executable,
                args=["-m", "maccabi_mcp.cli", "serve"],
                env={"MACCABI_RUN_DIR": temp},
            )
            for _ in range(2):
                clock.return_value += 500
                async with stdio_client(spec) as (r, w), ClientSession(r, w) as c:
                    info = await c.initialize()
                    assert "1Password" in info.instructions
                    state = await c.call_tool("session_status", {})
                    assert state.structuredContent["local_idle_seconds_remaining"] == 100
                    reply = await c.call_tool("find_lab_results", {"query": "B12"})
                    assert reply.structuredContent["status"] == "ok"
            assert p.private.await_count == 2
            p.login.assert_not_awaited()
        finally:
            service.cancel()
            with suppress(asyncio.CancelledError):
                await service
            os.umask(mask)


async def test_vault_check_is_owner_only_and_does_not_log_in(monkeypatch):
    p = portal.Portal()
    p.login = AsyncMock()
    read = AsyncMock(return_value="0" * 9)
    monkeypatch.setattr(vault, "read_identifier", read)
    assert (await ipc.request("vault_check"))["status"] == "unsupported"
    assert await p.dispatch("vault_check", {}) == {"status": "vault_ready"}
    read.side_effect = vault.VaultUnavailable("synthetic sensitive error")
    assert await p.dispatch("vault_check", {}) == {"status": "vault_unavailable"}
    p.login.assert_not_awaited()
