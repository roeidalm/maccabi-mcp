"""Synthetic offline archive tests. No browser, credentials or medical exports."""

import os
import stat

import pytest

from maccabi_mcp import archive

EXAMPLE = {"synthetic": ["בדיקה לדוגמה", {"marker": "synthetic-private-value"}]}


@pytest.fixture
def store(tmp_path, monkeypatch):
    state = tmp_path / "archive"
    credentials = tmp_path / "credentials"
    state.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    key = credentials / "maccabi-archive-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o400)
    monkeypatch.setenv("MACCABI_ARCHIVE_DIR", str(state))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    return state / "snapshot.enc", key


def test_round_trip_and_randomized_sealing(store, capsys):
    snapshot, key = store
    assert archive.configured() and archive.load() is None
    archive.save(EXAMPLE)
    first = snapshot.read_bytes()
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    assert list(snapshot.parent.iterdir()) == [snapshot]
    assert b"synthetic" not in first and "בדיקה לדוגמה".encode() not in first
    assert key.read_bytes() not in first
    assert archive.load() == EXAMPLE
    archive.save(EXAMPLE)
    assert first[:12] != snapshot.read_bytes()[:12]
    assert archive.load() == EXAMPLE
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("index", [0, 12, -1, None])
def test_refuse_damaged_snapshot_even_on_save(store, index):
    snapshot, _ = store
    archive.save(EXAMPLE)
    damaged = bytearray(snapshot.read_bytes())
    if index is None:
        damaged.clear()
    else:
        damaged[index] ^= 1
    snapshot.write_bytes(damaged)
    with pytest.raises(archive.ArchiveError):
        archive.load()
    with pytest.raises(archive.ArchiveError):
        archive.save({"other": 1})
    assert snapshot.read_bytes() == damaged


@pytest.mark.parametrize("size", [0, 16, 24, 31, 32, 33])
def test_wrong_key_never_replaces_archive(store, size):
    snapshot, key = store
    archive.save(EXAMPLE)
    original = snapshot.read_bytes()
    key.chmod(0o600)
    key.write_bytes(os.urandom(size))
    with pytest.raises(archive.ArchiveError):
        archive.load()
    with pytest.raises(archive.ArchiveError):
        archive.save({"other": 1})
    assert snapshot.read_bytes() == original


@pytest.mark.parametrize(
    "setting,value",
    [
        ("CREDENTIALS_DIRECTORY", ""),
        ("CREDENTIALS_DIRECTORY", "../relative"),
        ("MACCABI_ARCHIVE_DIR", ""),
        ("MACCABI_ARCHIVE_DIR", "../relative"),
    ],
)
def test_missing_path_never_falls_back_to_working_directory(store, monkeypatch, setting, value):
    snapshot, _ = store
    monkeypatch.setenv(setting, value)
    if setting == "MACCABI_ARCHIVE_DIR":
        assert archive.configured() == bool(value)
    with pytest.raises(archive.ArchiveError):
        archive.load()
    with pytest.raises(archive.ArchiveError):
        archive.save(EXAMPLE)
    assert not snapshot.exists()


@pytest.mark.parametrize(
    "problem",
    [
        "mode",
        "key-mode",
        "dir-mode",
        "link",
        "dir-link",
        "key-link",
        "key-dir-link",
        "multi-link",
        "key-missing",
        "fifo",
        "owner",
    ],
)
def test_refuse_unsafe_storage(store, monkeypatch, problem):
    snapshot, key = store
    archive.save(EXAMPLE)
    if problem == "mode":
        snapshot.chmod(0o644)
    elif problem == "key-mode":
        key.chmod(0o640)
    elif problem == "dir-mode":
        snapshot.parent.chmod(0o750)
    elif problem in {"link", "dir-link", "key-link", "key-dir-link"}:
        paths = {
            "link": snapshot,
            "dir-link": snapshot.parent,
            "key-link": key,
            "key-dir-link": key.parent,
        }
        target = paths[problem]
        original = target.rename(target.with_name("original"))
        target.symlink_to(original)
    elif problem == "multi-link":
        snapshot.with_name("additional").hardlink_to(snapshot)
    elif problem == "key-missing":
        key.unlink()
    elif problem == "fifo":
        snapshot.unlink()
        os.mkfifo(snapshot, 0o600)
    elif problem == "owner":
        monkeypatch.setattr(archive.os, "geteuid", lambda: -1)
    with pytest.raises(archive.ArchiveError):
        archive.load()
    with pytest.raises(archive.ArchiveError):
        archive.save(EXAMPLE)


def test_interrupted_write_keeps_old_snapshot_and_removes_encrypted_temp(store, monkeypatch):
    snapshot, _ = store
    archive.save({"version": 1})
    first = snapshot.read_bytes()

    def interrupt(*args, **kwargs):
        files = list(snapshot.parent.iterdir())
        assert len(files) == 2
        for path in files:
            assert path.suffix == ".enc"
            assert b"synthetic-private-value" not in path.read_bytes()
        raise OSError("synthetic-private-value")

    monkeypatch.setattr(archive.os, "replace", interrupt)
    with pytest.raises(archive.ArchiveError) as err:
        archive.save(EXAMPLE)
    assert "synthetic-private-value" not in str(err.value)
    assert err.value.__cause__ is None
    assert err.value.__context__ is None
    assert list(snapshot.parent.iterdir()) == [snapshot]
    assert snapshot.read_bytes() == first
    assert archive.load() == {"version": 1}


def test_enforce_bounds_and_valid_json(store, monkeypatch):
    snapshot, _ = store
    monkeypatch.setattr(archive, "_LIMIT", 64)
    archive.save({"valid": 1})
    for bad in ({"x": "x" * 128}, {"x": float("nan")}, [], {"x": object()}):
        with pytest.raises(archive.ArchiveError):
            archive.save(bad)
        assert archive.load() == {"valid": 1}
    snapshot.write_bytes(b"x" * 128)
    with pytest.raises(archive.ArchiveError):
        archive.load()
