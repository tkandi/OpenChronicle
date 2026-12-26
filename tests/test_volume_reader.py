import hashlib
import os
from threading import Event

import pytest

from openchronicle.capture import library, offline, scheduler, wire
from openchronicle.capture.volumes import Volumes


@pytest.fixture
def recovery_set(ac_root, monkeypatch, tmp_path):
    monkeypatch.setattr(library, "RESERVE", 0)
    for path in (ac_root, tmp_path):
        path.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    primary = {"image_base64": "A" * 2048}
    data = {"timestamp": "2026-02-03T10:11:12+08:00", "visible_text": "example",
            "screenshots": [primary, {"image_base64": "B" * 2048}], "screenshot": primary}
    paths = [scheduler._write_capture(data),
             scheduler._write_capture({"timestamp": data["timestamp"], "visible_text": "other"}),
             scheduler._write_capture({"timestamp": "2026-02-02T23:59:00-05:00",
                                       "screenshot": primary})]
    values = {p.stem: p.read_bytes() for p in paths}
    assert library.mirror_batch(ac_root, {k: hashlib.sha256(v).hexdigest()
                                         for k, v in values.items()}) == 3
    key = os.urandom(32)
    medium = tmp_path / "sealed"
    return values, key, medium, offline.export_set(ac_root, medium, key)


def test_read_without_buffer_or_catalog(recovery_set, monkeypatch, tmp_path):
    values, key, folder, pin = recovery_set
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path / "absent"))
    archive = Volumes([(folder, pin)], key)
    assert archive.summary()["archived"] == 3
    assert any("~" in k for k in values)
    assert [archive.read(k) for k in reversed(values)] == list(reversed(values.values()))
    assert len(wire.decode(archive.read(next(iter(values))))["screenshots"]) == 2
    with pytest.raises(FileNotFoundError):
        archive.read("missing")
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("fault", ["empty", "wrong", "pin", "partial", "link", "duplicate",
                                  "tamper", "manifest", "trailing", "hardlink"])
def test_damage_fails_closed(recovery_set, fault):
    values, key, folder, pin = recovery_set
    src = [(folder, pin)]
    vault = Volumes(src, key)
    file = folder / "000000.ocv"
    before = file.read_bytes()
    if fault == "empty":
        key = None
    elif fault == "wrong":
        key = os.urandom(32)
    elif fault == "pin":
        src = [(folder, "0"*64)]
    elif fault == "duplicate":
        src *= 2
    elif fault == "partial":
        file.write_bytes(before[:-1])
    elif fault == "trailing":
        file.write_bytes(before + b"!")
    elif fault == "manifest":
        (folder / "volumes.oc").unlink()
    elif fault == "link":
        file.rename(folder / "other")
        file.symlink_to(folder / "other")
    elif fault == "hardlink":
        os.link(file, folder / "other")
    else:
        file.write_bytes(before[:-1] + bytes([before[-1] ^ 1]))
    with pytest.raises(library.Unavailable):
        Volumes(src, key)
    if fault not in ("empty", "wrong", "pin", "duplicate"):
        assert vault.summary()["missing_or_wrong_size"] == len(values)
        with pytest.raises(library.Unavailable):
            vault.read(next(iter(values)))


def test_interruption_and_frame_authentication(recovery_set, monkeypatch):
    values, key, folder, pin = recovery_set
    stop = Event()
    stop.set()
    with pytest.raises(InterruptedError):
        Volumes([(folder, pin)], key, stop=stop)
    vault = Volumes([(folder, pin)], key)
    from openchronicle.capture import transfer
    read = transfer._read
    monkeypatch.setattr(transfer, "_read", lambda f, n: read(f, n)[:-1] + b"!" + b"?")
    with pytest.raises(library.Unavailable):
        vault.read(next(iter(values)))


def test_pinned_generation_crash_rebuild_and_fast_open(ac_root, recovery_set, monkeypatch):
    from openchronicle.capture import volume_index as index
    values, key, folder, pin = recovery_set
    src = [(folder, pin)]
    vault = Volumes(src, key)
    with monkeypatch.context() as scope:
        def interrupt(*args):
            raise OSError("disk full")
        scope.setattr(library, "_publish", interrupt)
        with pytest.raises(OSError):
            index.publish(ac_root, vault)
    revision = index.publish(ac_root, vault)
    path = ac_root / ".volume-index" / revision
    inode = path.stat().st_ino
    assert all(k.encode() not in path.read_bytes() for k in values)
    assert key not in path.read_bytes()
    assert index.publish(ac_root, vault) == revision and path.stat().st_ino == inode
    with monkeypatch.context() as scope:
        scope.setattr(hashlib, "file_digest", lambda *_: pytest.fail("bulk rescan"))
        opened = index.reopen(ac_root, src, key, revision)
        assert {k: opened.read(k) for k in values} == values
        with pytest.raises(ValueError):
            index.publish(ac_root, opened)
    with pytest.raises(ValueError):
        index.reopen(ac_root, src, key, "../unsafe")
    with pytest.raises(library.Unavailable):
        index.reopen(ac_root, [(folder, "0"*64)], key, revision)
    path.write_bytes(b"not the approved generation")
    with pytest.raises(library.Unavailable):
        index.reopen(ac_root, src, key, revision)
    with pytest.raises(library.Unavailable):
        index.publish(ac_root, vault)
    path.rename(path.with_suffix(".retained"))
    assert index.publish(ac_root, Volumes(src, key)) == revision
    assert path.with_suffix(".retained").exists()
    (ac_root / ".pid").touch()
    with pytest.raises(ValueError):
        index.reopen(ac_root, src, key, revision)


def test_fast_open_authenticates_selected_frame(ac_root, recovery_set):
    from openchronicle.capture import volume_index as index
    values, key, folder, pin = recovery_set
    src = [(folder, pin)]
    vault = Volumes(src, key)
    revision = index.publish(ac_root, vault)
    part = folder / "000000.ocv"
    raw = part.read_bytes()
    part.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    reopened = index.reopen(ac_root, src, key, revision)
    last = max(reopened.records, key=lambda k: reopened.records[k].offset)
    with pytest.raises(library.Unavailable):
        reopened.read(last)
    with pytest.raises(library.Unavailable):
        Volumes(src, key)
    assert reopened.read(min(reopened.records)) == values[min(reopened.records)]
