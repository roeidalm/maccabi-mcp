"""Offline checks of identity binding, ownership, revocation and private-only policy."""

import hashlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def module(name):
    source = Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location("test_only_" + name, source)
    obj = importlib.util.module_from_spec(spec)
    real_read = Path.read_text

    def read(path, *args, **kwargs):
        if path == Path("/opt/maccabi-mcp/dispatcher/tools.json"):
            return '{"recall_medical_context":{}}'
        return real_read(path, *args, **kwargs)

    with (
        patch.object(Path, "read_text", read),
        patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=4321)),
    ):
        spec.loader.exec_module(obj)
    return obj


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    a, b = module("adapter"), module("bridge")
    a.OWNERS.update({"telegram": "1234", "discord": "1234"})
    # Synthetic registry with a simulated administrator, including on a non-root dev host.
    a.REGISTRY = b.REGISTRY = tmp_path
    admin = module("member-admin")
    for actor, tenant in (("2345", "alpha"), ("3456", "beta")):
        digest = admin.actor_hash("discord", actor)
        assert digest == hashlib.sha256(("discord:" + actor).encode()).hexdigest()
        p = tmp_path / (digest + ".route")
        p.write_text(tenant + "\n")
        p.chmod(0o640)
    real = Path.lstat

    def owned(path):
        st = real(path)
        return SimpleNamespace(st_uid=0, st_mode=st.st_mode)

    monkeypatch.setattr(Path, "lstat", owned)
    return a, b


def test_only_configured_private_actors(isolated):
    a, b = isolated
    assert a.route("discord", "1234", "5678", "dm") == ("owner", "owner")
    assert a.route("telegram", "1234", "1234", "dm") == ("owner", "owner")
    assert a.route("telegram", "1234", "5678", "dm") is None
    for actor in ("1234", "2345", "3456"):
        for kind in ("group", "channel", "thread", "guild", None):
            assert a.route("discord", actor, "9876", kind) is None
    for actor in ("guest", "owner", "9876", "../alpha", "", None):
        assert a.route("discord", actor, "9876", "dm") is None
    assert a.route("telegram", "2345", "2345", "dm") is None
    assert a.route("unverified", "2345", "2345", "dm") is None
    assert b.bound("owner")


def test_routing_never_falls_back(isolated):
    a, b = isolated
    first = a.route("discord", "2345", "9001", "dm")
    second = a.route("discord", "3456", "9002", "dm")
    assert (first[0], second[0]) == ("alpha", "beta")
    assert not b.bound(first[1]) and not b.bound(second[1])
    b.MEMBER = first[0]
    assert b.bound(first[1]) and not b.bound(second[1]) and not b.bound("owner")
    assert not b.bound("../alpha") and not b.bound(None)
    path = b.REGISTRY / (first[1] + ".route")
    path.unlink()
    assert not b.bound(first[1])
    assert a.route("discord", "2345", "9001", "dm") is None
    for invalid in ("owner", "default", "root", "../owner", "beta/", "main", ""):
        path.write_text(invalid)
        path.chmod(0o640)
        assert a.route("discord", "2345", "9001", "dm") is None
    path.write_text("alpha")
    path.chmod(0o666)
    assert a.route("discord", "2345", "9001", "dm") is None
    path.unlink()
    path.symlink_to(b.REGISTRY / (second[1] + ".route"))
    assert a.route("discord", "2345", "9001", "dm") is None


def test_guards(isolated, monkeypatch):
    a, _ = isolated
    name = "maccabi_recall_medical_context"
    monkeypatch.setattr(a, "authorized", lambda: True)
    assert a.guard(name, {"medical": "private"}, {}, False) is None
    assert a.guard(name, {"medical": "private"}, {}, True) == a.BLOCK
    for state in ({"medical": "denied"}, {}, {"worker": True, "medical": "private"}):
        assert a.guard(name, state, {}, False) == a.BLOCK
    for tool in ("terminal", "search", "send_message", "memory", "delegate_task"):
        assert a.guard(tool, {"medical": "private"}, {}, False)["action"] == "block"
    monkeypatch.setattr(a, "authorized", lambda: False)
    assert a.guard(name, {"medical": "private"}, {}, False) == a.BLOCK
    assert a.HEALTH.search("מה אמרנו על הבדיקה")
    assert not a.HEALTH.search("מכבי תל אביב נגד מכבי חיפה")
