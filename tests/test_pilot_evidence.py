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


@pytest.fixture
def pilot(ac_root, monkeypatch):
    import os
    import time
    from threading import Event
    from types import SimpleNamespace
    from openchronicle.capture import (library, offline, rollout_review, volume_index,
                                       volume_pilot, volumes)

    monkeypatch.setattr(library, "RESERVE", 0)
    monkeypatch.setattr(volume_pilot.shutil, "disk_usage", lambda _: SimpleNamespace(free=150 << 30))
    pin = prepare(ac_root)
    now = int(time.time()) + 32*86400
    donor = ac_root.parent / "donor"
    ac_root.parent.chmod(0o700)
    donor.mkdir(mode=0o700)
    (donor / ".offline-copy").write_bytes(b"isolated-v1\n")
    (donor / "index.db").touch()
    (donor / "capture-buffer").mkdir()
    data = ('{"timestamp":"' + STAMP + '","visible_text":"alpha"}').encode()
    batch = {NAME: hashlib.sha256(data).hexdigest()}
    for folder in [donor, ac_root]:
        (folder / "capture-buffer" / (NAME + ".json")).write_bytes(data)
    key = os.urandom(32)
    medium = donor.parent / "medium"
    with monkeypatch.context() as ctx:
        ctx.setenv("OPENCHRONICLE_ROOT", str(donor))
        library.mirror_batch(donor, batch)
        version = offline.export_set(donor, medium, key)
    vault = volumes.Volumes([(medium, version)], key)
    volume_index.publish(ac_root, vault)
    trace = rollout_review.review([
        rollout_review.Window(t, 1, 1, 1, 100, 150 << 30, True, True, True)
        for t in range(now-3*86400+300, now+1, 300)], start=now-3*86400, now=now,
        capture_ms=1, search_ms=1)
    options = dict(queue_digest=pin, now=now, trace=trace, daily_high=2 << 30, staging=1 << 20,
                   other=3 << 30, busy=lambda: False, stop=Event())
    options["checkpoint"] = volume_pilot.baseline(ac_root, vault, batch, queue_digest=pin, now=now)
    return volume_pilot, vault, batch, options, medium


def test_selector_idempotence_restart_and_keyless_rollback(ac_root, pilot):
    from openchronicle.capture import catalog, library, offline

    switch, vault, batch, options, medium = pilot
    path = catalog.locate(NAME)
    raw = path.read_bytes()
    digest, n = switch.activate(ac_root, vault, batch, **options)
    assert n == 1 and switch.activate(ac_root, vault, batch, **options) == (digest, 0)
    added = path.parent / "increment.json"
    added.write_bytes(b"new")
    with switch.selected(ac_root, vault, batch, queue_digest=options["queue_digest"],
                         now=options["now"], receipt=digest):
        assert library.prefers_volume(NAME) and catalog.read(path)["visible_text"] == "alpha"
        with pytest.raises(ValueError):
            offline.rehearse(ac_root, batch)
        (medium / "000000.ocv").rename(medium / "removed")
        with pytest.raises(library.Unavailable):
            catalog.read(path)  # a hot copy must not mask a failed verification
    with pytest.raises(ValueError):
        switch.withdraw(ac_root, "wrong")
    assert switch.withdraw(ac_root, digest) and not switch.withdraw(ac_root, digest)
    assert not library.active() and path.read_bytes() == raw and added.read_bytes() == b"new"
    assert catalog.read(path)["visible_text"] == "alpha"


@pytest.mark.parametrize("fault", ["short", "stale", "revision", "recent", "busy", "space", "interrupt",
                                  "new_pending", "drained", "postcommit"])
def test_no_unsafe_switch(ac_root, pilot, monkeypatch, fault):
    from dataclasses import replace
    from openchronicle.capture import catalog, hot_window, retention

    switch, vault, batch, options, medium = pilot
    raw = catalog.locate(NAME).read_bytes()
    if fault == "short":
        options["trace"] = replace(options["trace"], shadow=False)
    elif fault == "stale":
        options["now"] += 300
    elif fault == "revision":
        execute(ac_root / evidence.PENDING, "UPDATE state SET value=2 WHERE key='generation'")
    elif fault == "recent":
        options["now"] -= 30*86400
        options["trace"] = replace(options["trace"], through=options["now"])
    elif fault == "busy":
        options["busy"] = lambda: True
    elif fault == "space":
        options["staging"] = 80 << 30
    elif fault == "interrupt":
        options["stop"].set()
    elif fault == "postcommit":
        original = retention.atomic
        def after(path, data):
            original(path, data)
            if data != switch._LEGACY:
                execute(ac_root / evidence.QUEUE, "UPDATE jobs SET attempts=attempts+1")
        monkeypatch.setattr(retention, "atomic", after)
    else:
        compare = hot_window.compare
        def race(*args):
            result = compare(*args)
            change = ("INSERT INTO pending VALUES(1)" if fault == "new_pending"
                      else "UPDATE state SET value=2 WHERE key='generation'")
            execute(ac_root / evidence.PENDING, change)
            return result
        monkeypatch.setattr(hot_window, "compare", race)
    with pytest.raises((ValueError, InterruptedError)):
        switch.activate(ac_root, vault, batch, **options)
    assert switch._read(switch._slot(ac_root)) == switch._LEGACY
    assert catalog.locate(NAME).read_bytes() == raw
