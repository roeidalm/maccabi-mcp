"""Synthetic profile notes, with no browser or network."""

import os
import stat

import pytest

from maccabi_mcp import archive, ipc, medical_memory, portal, records, server

REMEMBER = "remember_medical_context"
RECALL = "recall_medical_context"
NOTE = {"topic": "Labs", "summary": "Discuss synthetic B12 follow-up at next appointment."}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    store = tmp_path / "owner"
    credentials = tmp_path / "credentials"
    store.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    key = credentials / "maccabi-archive-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("MACCABI_ARCHIVE_DIR", str(store))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    return store, key


@pytest.fixture
def bound(storage):
    account = records.account_binding("0" * 9)
    archive.save(records.check_profile(account, "MockOwner TestPerson"))
    return storage[0]


async def test_offline_notes_mcp_and_replacement(bound, monkeypatch):
    process = portal.Portal()

    async def dispatch(op, **params):
        assert op in ipc.TOOLS
        return await process.dispatch(op, params)

    monkeypatch.setattr(server, "request", dispatch)
    mcp = server.create_server()
    old = (bound / "snapshot.enc").read_bytes()
    assert (await mcp.call_tool(RECALL, {}))[1]["status"] == "empty"
    _, saved = await mcp.call_tool(REMEMBER, NOTE)
    assert saved["status"] == "ok" and not saved["replaced"]
    assert "summary" not in saved
    path = bound / medical_memory._FILE
    assert NOTE["summary"].encode() not in path.read_bytes()
    assert b"Labs" not in path.read_bytes()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (bound / "snapshot.enc").read_bytes() == old
    await process.dispatch("logout", {})
    process = portal.Portal()
    _, result = await mcp.call_tool(RECALL, {"topic": "labs"})
    assert result["items"] == [{**NOTE, "updated_at": saved["updated_at"]}]
    new = {"topic": "Labs", "summary": "Updated after follow-up."}
    _, result = await mcp.call_tool(REMEMBER, new)
    assert result["replaced"]
    _, result = await mcp.call_tool(REMEMBER, {"topic": "בדיקות", "summary": "מעקב במרפאה"})
    assert result["status"] == "ok"
    _, result = await mcp.call_tool(RECALL, {})
    assert [i["summary"] for i in result["items"]] == ["מעקב במרפאה", new["summary"]]
    assert (await mcp.call_tool(RECALL, {"topic": "none"}))[1]["items"] == []
    assert not process.active and not process.page


async def test_requires_archive_and_existing_profile(storage, monkeypatch):
    service = portal.Portal()
    for op, params in ((REMEMBER, NOTE), (RECALL, {})):
        assert (await service.dispatch(op, params))["status"] == "initial_sync_required"
    assert not list(storage[0].iterdir())
    monkeypatch.delenv("MACCABI_ARCHIVE_DIR")
    for op, params in ((REMEMBER, NOTE), (RECALL, {})):
        assert (await service.dispatch(op, params))["status"] == "archive_disabled"


@pytest.mark.parametrize("changed", ["account", "profile", "ciphertext", "key"])
async def test_offline_isolation_and_no_overwrite_on_failure(bound, storage, changed):
    service = portal.Portal()
    assert (await service.dispatch(REMEMBER, NOTE))["status"] == "ok"
    path = bound / medical_memory._FILE
    if changed == "ciphertext":
        path.write_bytes(path.read_bytes()[:-1])
    elif changed == "key":
        storage[1].write_bytes(os.urandom(32))
    else:
        snapshot = archive.load()
        snapshot[changed] = "Different Member" if changed == "profile" else {"tag": "other"}
        archive.save(snapshot)
    before = path.read_bytes()
    for op, params in ((RECALL, {}), (REMEMBER, NOTE)):
        result = await service.dispatch(op, params)
        assert result["status"] == "archive_unavailable"
        assert NOTE["summary"] not in str(result)
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  ",
        None,
        9,
        "x" * 481,
        "Member 000000000",
        "OTP 2222",
        "password entered",
        "username X",
        "Cookie: fake",
        "api key example",
        "https://example.invalid",
        "test@example.invalid",
        "MockOwner TestPerson",
        "TestPerson",
        "Synthetic\nMember",
        "raw\tdata",
        "תעודת זהות",
        "סיסמה",
        "קוד אימות",
        "טלפון",
        "050-000-0000",
        "ת.ז. 000000000",
        "base64 ZmFrZQ==",
        "Results: OK",
        '{"status":"ok","value":"synthetic"}',
        "A\u202eB",
    ],
)
async def test_reject_sensitive_or_unstructured_input(bound, value):
    process = portal.Portal()
    for field in ("summary", "topic"):
        response = await process.dispatch(REMEMBER, {**NOTE, field: value})
        assert response == {"status": "invalid_input"}
    assert not (bound / medical_memory._FILE).exists()


async def test_reject_unknown_parameters_and_bound_profile_capacity(bound):
    service = portal.Portal()
    for op, params in ((REMEMBER, {**NOTE, "profile": "other"}), (RECALL, {"file": "other"})):
        assert await service.dispatch(op, params) == {"status": "invalid_input"}
    for number in range(16):
        assert (await service.dispatch(REMEMBER, {**NOTE, "topic": f"Topic {number}"}))[
            "status"
        ] == "ok"
    assert await service.dispatch(REMEMBER, NOTE) == {"status": "topic_limit"}
    assert (await service.dispatch(REMEMBER, {**NOTE, "topic": "Topic 2"}))["replaced"]
    assert len((await service.dispatch(RECALL, {}))["items"]) == 16
