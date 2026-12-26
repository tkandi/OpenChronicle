import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from openchronicle.capture import pilot_evidence as evidence

STAMP = "2026-02-03T10:11:12+08:00"
NAME = "2026-02-03T10-11-12p08-00"
WHEN = int(datetime.fromisoformat(STAMP).timestamp()) + 120


def execute(file, sql):
    file.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(file)) as db:
        db.executescript(sql)


def prepare(root):
    root.chmod(0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")
    (root / ".retention-guard.json").write_bytes(b'{"blocked":true}')
    execute(root / evidence.PENDING, """
        CREATE TABLE state(key TEXT PRIMARY KEY,value REAL);
        INSERT INTO state VALUES('generation',1);
        CREATE TABLE enqueues(generation); CREATE TABLE pending(id); CREATE TABLE losses(day);""")
    execute(root / evidence.QUEUE, """
        CREATE TABLE jobs(id INTEGER PRIMARY KEY,attempts);
        INSERT INTO jobs VALUES(1,7);
        CREATE TABLE delivery(job_id INTEGER PRIMARY KEY,phase,lease);
        INSERT INTO delivery VALUES(1,'quarantined',NULL);""")
    (root / evidence.HOLD).touch()
    execute(root / "index.db", f"""
        CREATE TABLE timeline_progress(singleton,scan_end);
        INSERT INTO timeline_progress VALUES(1,'2026-02-03T10:12:12+08:00');
        CREATE TABLE captures(id,timestamp);
        INSERT INTO captures VALUES('{NAME}','{STAMP}');
        CREATE TABLE capture_versions(id); CREATE TABLE capture_gaps(id);
        CREATE TABLE capture_retirements(id); CREATE TABLE classifier_pending_writes(session_id);
        CREATE TABLE timeline_blocks(start_time,end_time,capture_count,entries);
        INSERT INTO timeline_blocks VALUES('{STAMP}','2026-02-03T10:12:00+08:00',1,'[1]');
        CREATE TABLE sessions(start_time,end_time,status,classified_end);
        INSERT INTO sessions VALUES('{STAMP}','2026-02-03T10:12:00+08:00','reduced',
                                     '2026-02-03T10:12:00+08:00');""")
    return hashlib.sha256((root / evidence.QUEUE).read_bytes()).hexdigest()


@pytest.mark.parametrize("file,sql,reason", [
    (evidence.PENDING, "INSERT INTO state VALUES('recovery_floor',1)", "protected_floor"),
    (evidence.PENDING, "INSERT INTO losses VALUES(1)", "pending_or_loss"),
    (evidence.PENDING, "INSERT INTO enqueues VALUES(2)", "untracked_enqueue"),
    (evidence.PENDING, "INSERT INTO pending VALUES('private')", "pending_or_loss"),
    (evidence.PENDING, "DELETE FROM state", "invalid_generation"),
    (evidence.QUEUE, "UPDATE jobs SET attempts=attempts+1", "relay_changed"),
    (evidence.QUEUE, "UPDATE delivery SET lease=1", "relay_changed"),
    ("index.db", "INSERT INTO classifier_pending_writes VALUES(1)", "unconfirmed"),
    ("index.db", "UPDATE sessions SET classified_end=NULL", "unproved_coverage"),
    ("index.db", "UPDATE timeline_blocks SET capture_count=0", "unproved_coverage"),
    ("index.db", "INSERT INTO capture_gaps SELECT id FROM captures", "unproved_coverage"),
    ("index.db", "INSERT INTO timeline_blocks SELECT * FROM timeline_blocks", "unproved_coverage")])
def test_stable_proof_or_explicit_block(ac_root, file, sql, reason):
    pin = prepare(ac_root)
    check = lambda: evidence.checkpoint(ac_root, {NAME}, queue_digest=pin, now=WHEN)
    a = check()
    assert not a["reasons"] and a == check()
    execute(ac_root / file, sql)
    b = check()
    assert reason in b["reasons"] and a["token"] != b["token"]


def test_missing_protection_and_outstanding_wal(ac_root):
    pin = prepare(ac_root)
    (ac_root / "index.db-wal").write_bytes(b"open")
    with pytest.raises(ValueError):
        evidence.checkpoint(ac_root, {NAME}, queue_digest=pin, now=WHEN)
    (ac_root / "index.db-wal").unlink()
    (ac_root / evidence.HOLD).unlink()
    with pytest.raises((OSError, ValueError)):
        evidence.checkpoint(ac_root, {NAME}, queue_digest=pin, now=WHEN)
