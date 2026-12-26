import hashlib
import os
import sqlite3
import threading

import pytest

from openchronicle.capture import library, offline, scheduler
from openchronicle.mcp import captures


@pytest.fixture
def sealed(ac_root, monkeypatch):
    monkeypatch.setattr(library, "RESERVE", 0)
    monkeypatch.setattr(offline, "_INTERVAL", 0)
    monkeypatch.setattr(os, "getloadavg", lambda: (0,), raising=False)
    monkeypatch.setattr(offline.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 2**40}))
    ac_root.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    (ac_root / ".retention-guard.json").write_text('{"blocked":true,"reason":"test"}')
    path = ac_root / "private/content-privacy/pending.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE pending(id TEXT);
        CREATE TABLE state(key TEXT, value REAL);
        INSERT INTO state VALUES('generation',100),('recovery_floor',1);
        """)
    db.close()
    files = [scheduler._write_capture({"timestamp": f"2026-02-03T10:11:1{i}+08:00",
                                       "visible_text": "example"}) for i in range(2)]
    manifest = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    stop = threading.Event()
    stop.set()
    assert offline.schedule(ac_root, manifest, stop)["remaining"] == 2
    stop.clear()
    assert offline.schedule(ac_root, manifest, stop)["added"] == 2
    assert offline.schedule(ac_root, manifest, stop)["added"] == 0
    return path, manifest, files


def test_reversible_handoff(sealed, ac_root):
    path, manifest, files = sealed
    before = path.read_bytes()
    assert offline.rehearse(ac_root, manifest) == 2
    assert offline.rehearse(ac_root, manifest) == 0
    assert not any(p.exists() for p in files)
    assert all(captures.read_recent_capture(file_stem=p.stem)["source"] == "archive" for p in files)
    assert offline.rehearse(ac_root, manifest, undo=True) == 2
    assert offline.rehearse(ac_root, manifest, undo=True) == 0
    assert path.read_bytes() == before
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == manifest[p.stem] for p in files)


def test_queue_generation_change_aborts_and_reverses(sealed, ac_root, monkeypatch):
    path, manifest, files = sealed
    sync = offline.catalog._sync

    def concurrent(folder):
        sync(folder)
        if folder.name == ".parked-originals":
            with sqlite3.connect(path) as db:
                db.execute("update state set value=value+1 where key='generation'")
            db.close()

    monkeypatch.setattr(offline.catalog, "_sync", concurrent)
    with pytest.raises(ValueError):
        offline.rehearse(ac_root, manifest)
    assert all(p.exists() for p in files)
    with sqlite3.connect(path) as db:
        db.execute("insert into pending values('test')")
    db.close()
    with pytest.raises(ValueError):
        offline.rehearse(ac_root, manifest)


def test_two_volumes_restore_without_source(ac_root, sealed, tmp_path, monkeypatch):
    _, _, files = sealed
    tmp_path.chmod(0o700)
    medium = tmp_path / "medium"
    key = os.urandom(32)
    monkeypatch.setattr(library, "MAX_ITEMS", 1)
    digest = offline.export_set(ac_root, medium, key)
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path / "absent"))
    from openchronicle.capture import recover_set
    work = tmp_path / "verify"
    work.mkdir(mode=0o700)
    assert recover_set.verify(medium, work, key, digest) == 2
    assert not list(work.iterdir())
    with pytest.raises(ValueError):
        recover_set.verify(medium, work, key, "0"*64)
    out = tmp_path / "out"
    assert offline.restore_set(medium, out, key, digest) == 2
    assert [p.read_bytes() for p in files] == [(out / "capture-buffer" / p.name).read_bytes() for p in files]
    (medium / "000001.ocv").unlink()
    with pytest.raises(FileNotFoundError):
        offline.restore_set(medium, tmp_path / "error", key, digest)
    assert not (tmp_path / "error").exists()
