import hashlib
import sqlite3

import pytest

from openchronicle.capture import library as lib

KEY = "2026-08-01T12-00-01p08-00"
RAW = b'{"timestamp":"2026-08-01T12:00:01+08:00", "v":"unchanged"}\n'
BATCH = {KEY: hashlib.sha256(RAW).hexdigest()}


def mark(root):
    root.mkdir(exist_ok=True, mode=0o700)
    root.chmod(0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")


@pytest.fixture
def cold(ac_root, monkeypatch):
    monkeypatch.setattr(lib, "RESERVE", 0)
    mark(ac_root)
    sqlite3.connect(ac_root / "index.db").close()
    original = ac_root / "capture-buffer" / (KEY + ".json")
    original.write_bytes(RAW)
    return ac_root, original


def test_additive_and_restore(cold, tmp_path):
    root, hot = cold
    out = tmp_path / "new"
    mark(out)
    assert lib.mirror_batch(root, BATCH) == 1
    assert lib.mirror_batch(root, BATCH) == 0
    assert lib.sources() == [hot]
    assert lib.original(KEY) == hot.read_bytes() == RAW
    assert lib.restore_batch(root, out, [KEY]) == 1
    assert lib.restore_batch(root, out, [KEY]) == 0
    restored = out / "capture-buffer" / hot.name
    assert restored.stat().st_mtime_ns == hot.stat().st_mtime_ns
    assert restored.read_bytes() == RAW and not restored.samefile(hot)
    restored.write_bytes(b"new content")
    with pytest.raises(ValueError):
        lib.restore_batch(root, out, [KEY])
    assert restored.read_bytes() == b"new content"
    with pytest.raises(ValueError):
        lib.restore_batch(root, root, [KEY])


def test_restart_after_publication(cold, monkeypatch):
    root, hot = cold
    publish = lib._publish

    def crash(*args):
        publish(*args)
        raise InterruptedError

    monkeypatch.setattr(lib, "_publish", crash)
    with pytest.raises(InterruptedError):
        lib.mirror_batch(root, BATCH)
    assert not lib.directory() and hot.read_bytes() == RAW
    monkeypatch.setattr(lib, "_publish", publish)
    assert lib.mirror_batch(root, BATCH) == 1
    hot.write_bytes(b"changed")
    with pytest.raises(ValueError):
        lib.mirror_batch(root, BATCH)
    assert lib.original(KEY) == RAW


def test_limits_and_safety(cold, monkeypatch):
    root, hot = cold
    with pytest.raises(ValueError):
        lib.mirror_batch(root, {"../escape": "0"})
    with pytest.raises(ValueError):
        lib.mirror_batch(root, {str(k): "0" for k in range(101)})
    monkeypatch.setattr(lib, "RESERVE", 2**63)
    with pytest.raises(ValueError):
        lib.mirror_batch(root, BATCH)
    assert not lib.active()
    monkeypatch.setattr(lib, "RESERVE", 0)
    (root / ".offline-copy").write_bytes(b"wrong")
    with pytest.raises(ValueError):
        lib.mirror_batch(root, BATCH)
    assert hot.read_bytes() == RAW


def test_unavailable_not_missing(cold):
    root, hot = cold
    lib.mirror_batch(root, BATCH)
    obj = lib.object_path(root, KEY)
    obj.write_bytes(b"bad")
    with pytest.raises(lib.Unavailable):
        lib.original(KEY)
    obj.unlink()
    obj.symlink_to(hot)
    with pytest.raises(lib.Unavailable):
        lib.original(KEY)
    (root / lib.MAP).rename(root / "away")
    with pytest.raises(lib.Unavailable):
        lib.directory()
