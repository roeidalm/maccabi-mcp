import asyncio
import ipaddress
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import gateway as g
import pytest
import task
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

TEST_NET = ipaddress.ip_network("100.64.0.0/10")
IP = str(TEST_NET[1])
OTHER = str(TEST_NET[2])


@pytest.fixture
def client(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(task, "HOME", tmp_path)
    monkeypatch.setattr(task, "KEY", tmp_path / "device.pem")
    monkeypatch.setattr(task, "OPENSSL", shutil.which("openssl"))
    monkeypatch.setattr(g, "NAME", "relay.example.invalid")
    monkeypatch.setattr(g, "PORT", "12345")
    monkeypatch.setattr(g, "BASE", f"https://{g.NAME}:{g.PORT}")
    monkeypatch.setattr(task, "BASE", g.BASE)
    shutil.copyfile(Path(task.__file__), tmp_path / "task.py")
    monkeypatch.setattr(g, "PEERS", tmp_path / "peers")
    g.PEERS.write_text(json.dumps({"expires": time.time() + 20, "ips": [IP, OTHER]}))
    monkeypatch.setattr(g, "ROOT", tmp_path)
    (tmp_path / "SKILL.md").write_text("test only")
    app = Starlette(routes=[Route("/{path:path}", g.endpoint, methods=["GET", "POST"])])
    app.state.challenges = g.Challenges()
    app.state.tools = [{"name": n} for n in sorted(g.ALLOWED)]
    app.state.schemas = {n: {"properties": {}} for n in g.ALLOWED}
    app.state.init = SimpleNamespace(instructions="test")
    app.state.lock = asyncio.Lock()
    public = bytes.fromhex(task.setup())
    assert bytes.fromhex(task.setup()) == public
    monkeypatch.setattr(g, "trusted", lambda ip: public if ip == IP else None)
    c = TestClient(
        app,
        headers={
            "X-Forwarded-For": IP,
            "X-Forwarded-Host": g.NAME + ":" + g.PORT,
            "X-Forwarded-Proto": "https",
            "Content-Type": "application/json",
        },
    )
    c.calls = []

    def transport(path, body=None, headers=None, timeout=None):
        args = ("POST" if body is not None else "GET", path)
        kw = {"content": body, "headers": headers or {}}
        c.calls.append((args, kw))
        resp = c.request(*args, **kw)
        resp.raise_for_status()
        return resp.text

    monkeypatch.setattr(task, "transport", transport)
    return c


def test_repeat_discovery(client, capsys):
    for _ in range(2):
        task.run(["check"])
        r = json.loads(capsys.readouterr().out)
        assert len(r["tools"]) == 20 and r["skill"]
    assert client.get("/skill").status_code == 403
    assert client.get("/challenge", headers={"Origin": "https://example.com"}).status_code == 403
    assert client.get("/challenge", headers={"Tailscale-Funnel-Request": "1"}).status_code == 403


def test_single_use_and_peer(client):
    task.request("/skill")
    args, kw = client.calls[-1]
    assert client.request(*args, **kw).status_code == 403
    assert (
        client.get("/skill", headers={**kw["headers"], "X-Forwarded-For": OTHER}).status_code == 403
    )
    g.PEERS.write_text(json.dumps({"expires": time.time() - 1, "ips": [IP]}))
    assert client.get("/challenge").status_code == 403


def test_wrong_key(client, monkeypatch, tmp_path):
    import httpx

    monkeypatch.setattr(task, "KEY", tmp_path / "other.pem")
    task.setup()
    with pytest.raises(httpx.HTTPStatusError) as ex:
        task.request("/skill")
    assert ex.value.response.status_code == 403


def test_only_explicit_tool_set(client):
    assert not ({"login", "review", "approve", "authorize", "execute", "logout"} & g.ALLOWED)
    for tool, opts in [
        ("approve", {}),
        ("read_record", {"path": "file"}),
        ("prepare_booking", {"approve": True}),
    ]:
        with pytest.raises(ValueError):
            g.validate(client.app.state, tool, opts)


def test_block_malformed_public_inputs(client):
    client.app.state.schemas["search_laboratories"] = {"properties": {"city": {}}}
    with pytest.raises(ValueError):
        g.validate(client.app.state, "search_laboratories", {"city": "רחוב 123"})


def test_forbidden_if_unpaired(client, monkeypatch):
    monkeypatch.setattr(g, "trusted", lambda ip: None)
    assert client.get("/skill").status_code == 403
    assert client.post("/mcp", json={}).status_code == 403


def test_full_tool_dispatch_offline(client, monkeypatch, capsys):
    from jsonschema import validate

    from maccabi_mcp.server import create_server

    schemas = {tool.name: tool.inputSchema for tool in asyncio.run(create_server().list_tools())}
    assert set(schemas) == g.ALLOWED
    client.app.state.schemas = schemas
    calls = []

    async def archive(name, args):
        assert name not in g.PUBLIC
        calls.append((name, args))
        return SimpleNamespace(
            structuredContent={"status": "synthetic", "tool": name}, isError=False
        )

    async def directory(name, args):
        assert name in g.PUBLIC
        calls.append((name, args))
        return {"status": "synthetic", "tool": name}

    client.app.state.client = SimpleNamespace(call_tool=archive)
    monkeypatch.setattr(g, "lookup", directory)
    args = {
        "search_laboratories": {"city": "עיר בדויה"},
        "laboratory_details": {"branch_key": "f" * 32},
        "search_doctors": {"specialty": "עיניים"},
        "list_appointments": {"source": "archive"},
        "archive_status": {},
        "remember_medical_context": {"topic": "demo", "summary": "synthetic"},
        "recall_medical_context": {"topic": "demo"},
        "review_referrals": {"limit": 4},
        "session_status": {},
        "list_documents": {},
        "read_document_chunk": {"document_id": "demo", "size": 512},
        "read_record": {"section": "visits", "source": "archive"},
        "find_lab_results": {"query": "synthetic", "source": "archive", "include_values": False},
        "sync_records": {"section": "labs"},
        "list_clinic_slots": {"doctor_key": "demo", "doctor": "רופא בדוי"},
        "list_slots": {"doctor": "רופא בדוי"},
        "prepare_message": {"doctor": "רופא בדוי", "message": "טקסט בדיקה"},
        "action_status": {"review_id": "dummy"},
    }
    for code in ("prepare_booking", "prepare_cancellation"):
        args[code] = {"doctor": "רופא בדוי", "date": "2099-03-03", "time": "13:00"}
    assert set(args) == set(schemas)
    for name, payload in args.items():
        validate(payload, schemas[name])
        task.run(["call", name, json.dumps(payload)])
        expected = (
            {"status": "synthetic", "tool": name} if name in g.PUBLIC else {"status": "synthetic"}
        )
        assert json.loads(capsys.readouterr().out) == expected
    assert list(args.items()) == calls


def test_tampered_body(client, monkeypatch):
    import httpx

    original = task.transport

    def tamper(path, body=None, headers=None, timeout=30):
        if path == "/mcp":
            body = body.replace(b"tools/list", b"initialize")
        return original(path, body, headers, timeout)

    monkeypatch.setattr(task, "transport", tamper)
    with pytest.raises(httpx.HTTPStatusError) as ex:
        task.rpc("tools/list", {})
    assert ex.value.response.status_code == 403


def test_only_served_copy_contains_endpoint(client):
    from relay_template import render_client

    template = g.ROOT / "task.py"
    original = template.read_bytes()
    response = client.get("/task.py")
    assert response.status_code == 200
    assert response.content == render_client(template, g.NAME, int(g.PORT))
    assert g.BASE.encode() in response.content and b"HOST_PLACEHOLDER" not in response.content
    assert template.read_bytes() == original and g.BASE.encode() not in original
    for bad_host in ("", "bad/user", "host?param=1", 'example.invalid"'):
        with pytest.raises(ValueError):
            render_client(template, bad_host, int(g.PORT))


def test_catalog_never_substitutes_another_city(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "CACHE", tmp_path)
    page = tmp_path / "pages-1.json"
    data = {"status": "ok", "laboratories": [{"name": "sample"}]}
    page.write_text(json.dumps(data))
    name = "search_laboratories"
    assert g.directory(name, {"city": "עיר א"})["status"] == "city_unavailable"
    page.write_text(json.dumps(dict(data, catalog_city="עיר א")))
    assert g.directory(name, {"city": "עיר ב"})["status"] == "city_unavailable"
    result = g.directory(name, {"city": "עיר א"})
    assert result["status"] == "ok" and "catalog_city" not in result
