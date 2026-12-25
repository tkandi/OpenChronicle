import hashlib
import sqlite3
from contextlib import closing

import pytest

from openchronicle.queue_guard import isolate


def legacy(root):
    root.chmod(0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")
    q = root / "pa-shared-queue"
    q.mkdir(mode=0o700)
    p = q / "queue.sqlite3"
    with closing(sqlite3.connect(p)) as c, c:
        c.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,digest,privacy_revision,state,payload,attempts)")
        for i, state in enumerate(("queued", "running", "done", "failed")):
            payload = bytes([i])
            c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)",
                      (str(i), hashlib.sha256(payload).hexdigest(), "off", state, payload, i))
    return p


def test_cold_hold_required_and_never_requeues(tmp_path):
    p = legacy(tmp_path)
    with pytest.raises(FileNotFoundError):
        isolate(tmp_path)
    (p.parent / "hold-upstream").touch()
    with closing(sqlite3.connect(p)) as db:
        before = db.execute("SELECT * FROM jobs").fetchall()
        for _ in range(2):
            assert isolate(tmp_path) == dict(quarantined=1, unknown=1, done=1, failed=1)
            assert db.execute("SELECT * FROM jobs").fetchall() == before


def test_integrity_mismatch_rolls_back_entire_batch(tmp_path):
    p = legacy(tmp_path)
    (p.parent / "hold-upstream").touch()
    with closing(sqlite3.connect(p)) as db:
        db.execute("UPDATE jobs SET payload=x'55' WHERE state='running'")
        db.commit()
        with pytest.raises(ValueError):
            isolate(tmp_path)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='delivery'").fetchall()


@pytest.mark.parametrize("issue", ["link", "wal", "unmarked", "permissions"])
def test_unsafe_migration_rejected(tmp_path, issue):
    p = legacy(tmp_path)
    (p.parent / "hold-upstream").touch()
    if issue == "link":
        p.rename(p.with_suffix(".other"))
        p.symlink_to(p.with_suffix(".other"))
    if issue == "wal":
        p.with_suffix(".sqlite3-wal").write_bytes(b"x")
    if issue == "unmarked":
        (tmp_path / ".offline-copy").write_bytes(b"")
    if issue == "permissions":
        tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        isolate(tmp_path)
