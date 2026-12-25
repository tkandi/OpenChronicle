import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from openchronicle import paths, privacy_pending
from openchronicle.capture import archive, retention, scheduler
from openchronicle.store import fts
from openchronicle.timeline import store

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def cold(root, count=1, age=240):
    root.chmod(0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")
    privacy_pending.stats()
    with fts.cursor() as c:
        store.set_scan_end(c, NOW)
    result = []
    for i in range(count):
        t = NOW - timedelta(hours=age, seconds=i)
        p = paths.capture_buffer_dir() / (scheduler._safe_filename(t.isoformat()) + ".json")
        p.write_text(json.dumps(dict(timestamp=t.isoformat(), screenshot={"image_base64": "marker"})))
        os.utime(p, (t.timestamp(), t.timestamp()))
        result.append(p)
    return result


def seal(root):
    return archive.seal(root, hours=168, image_hours=24, max_mb=5000)


def clean():
    return scheduler.cleanup_buffer(168, NOW.isoformat(), screenshot_retention_hours=24)


@pytest.mark.parametrize("state", [
    {"count": 1}, {"count": 1, "oldest": 123}, {"count": True},
    {"count": 1, "recovery_floor": 456, "oldest": 123, "generation": 1},
    {"count": 0, "recovery_floor": float("nan")}, {"count": 0, "oldest": 1},
    {"unavailable": True}, {"count": 1, "oldest": "bad", "recovery_floor": 123},
])
def test_incomplete_or_corrupt_barrier_cannot_authorize_cleanup(ac_root, monkeypatch, state):
    p, = cold(ac_root)
    monkeypatch.setattr(privacy_pending, "stats", lambda: state)
    assert not any(clean().values())
    assert p.is_file() and retention.status()["blocked"]


@pytest.mark.parametrize("drained", [True, False])
def test_enqueue_between_plan_and_execution_stops_every_action(ac_root, monkeypatch, drained):
    p, = cold(ac_root)
    original = retention.plan

    def race(*args):
        actions = original(*args)
        with privacy_pending._db() as c, c:
            c.execute("INSERT INTO state VALUES('generation',1)")
            if not drained:
                c.execute("INSERT INTO pending VALUES('fixture',1,x'12')")
                c.execute("INSERT INTO state VALUES('recovery_floor',1)")
        return actions

    monkeypatch.setattr(retention, "plan", race)
    assert not any(clean().values()) and p.is_file()
    assert retention.status()["reason"] == "privacy_changed"


def test_enqueue_serialized_during_final_action(ac_root, monkeypatch):
    from openchronicle.capture import catalog
    cold(ac_root)
    retire = catalog.retire

    def fenced(conn, path):
        with privacy_pending._db() as contender:
            contender.execute("PRAGMA busy_timeout=0")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                contender.execute("BEGIN IMMEDIATE")
        retire(conn, path)

    monkeypatch.setattr(catalog, "retire", fenced)
    assert clean()["deleted"] == 1


def test_generation_and_completed_interval_required_even_when_empty(ac_root):
    p, = cold(ac_root)
    start = NOW - timedelta(days=20)
    with privacy_pending._db() as c, c:
        c.execute("INSERT INTO state VALUES('recovery_floor',?)", (start.timestamp(),))
    assert clean()["deleted"] == 0
    digest = seal(ac_root)
    with pytest.raises(ValueError):
        archive.review_batch(ac_root, digest)
    privacy_pending.finish_recovery(NOW, generation=0)
    privacy_pending.finish_recovery(NOW, generation=0, start=start + timedelta(seconds=1))
    assert privacy_pending.stats()["recovery_floor"] == start.timestamp()
    privacy_pending.finish_recovery(NOW, generation=0, start=start)
    assert privacy_pending.stats()["recovery_floor"] is None
    assert not any(clean().values()) and retention.status()["blocked"] and p.exists()
    with pytest.raises(ValueError):
        archive.review_batch(ac_root, digest)


@pytest.mark.parametrize("age,kind", [(240, "deleted"), (48, "stripped")])
def test_review_bounded_reversible_batches(ac_root, age, kind):
    paths0 = cold(ac_root, 106, age)
    before = [p.read_bytes() for p in paths0]
    assert not any(clean().values())
    digest = seal(ac_root)
    assert archive.review_batch(ac_root, digest)[kind] == retention.MAX_ITEMS
    assert not any(clean().values())
    assert archive.review_batch(ac_root, digest)[kind] == 6
    assert not any(archive.review_batch(ac_root, digest).values())
    assert not retention.status()["blocked"]
    for p, raw in zip(paths0, before, strict=True):
        assert (ac_root / ".review-archive" / "files" / p.name).read_bytes() == raw
        if kind == "stripped":
            assert "marker" not in p.read_text()


@pytest.mark.parametrize("problem", ["manifest", "source", "copy", "generation", "extra"])
def test_changed_review_inputs_stop_before_first_action(ac_root, problem):
    paths0 = cold(ac_root, 3)
    digest = seal(ac_root)
    folder = ac_root / ".review-archive"
    if problem == "manifest":
        digest = "0" * 64
    if problem == "source":
        paths0[-1].write_text("other")
    if problem == "copy":
        (folder / "files" / paths0[-1].name).write_text("other")
    if problem == "generation":
        with privacy_pending._db() as db, db:
            db.execute("INSERT INTO state VALUES('generation',1)")
    if problem == "extra":
        (paths.capture_buffer_dir() / "extra.json").write_text("{}")
    with pytest.raises(ValueError):
        archive.review_batch(ac_root, digest)
    assert all(p.exists() for p in paths0)


def prepare(root, gap=False, pending=False):
    files = cold(root, 104)
    (root / "config.toml").write_text("[capture]\ncontent_privacy_enabled=false\n")
    floor = NOW - timedelta(days=12)
    with privacy_pending._db() as c, c:
        c.execute("INSERT INTO state VALUES('recovery_floor',?)", (floor.timestamp(),))
        c.execute("INSERT INTO state VALUES('generation',8)")
    with fts.cursor() as c:
        c.execute("INSERT INTO timeline_blocks VALUES('block',?,?,'UTC','[\"test\"]','[]',?,?)",
                  ((floor + timedelta(seconds=int(gap))).isoformat(), NOW.isoformat(), len(files), NOW.isoformat()))
        if pending:
            c.execute("INSERT INTO classifier_pending_writes VALUES('s','b','intent')")
        for p in files:
            from openchronicle.capture.catalog import backfill
            backfill(c, p)
    assert not any(clean().values())
    return files, seal(root)


def test_disabled_stranded_floor_proof_drain_and_fresh_restore(ac_root):
    files, digest = prepare(ac_root)
    assert archive.coverage(ac_root, digest)["eligible"]
    archive.resolve_floor(ac_root, digest)
    assert retention.status()["blocked"] and privacy_pending.stats()["recovery_floor"] is None
    assert archive.review_batch(ac_root, digest)["deleted"] == 100
    assert archive.review_batch(ac_root, digest)["deleted"] == 4
    assert not any(archive.review_batch(ac_root, digest).values())
    extra = paths.capture_buffer_dir() / "new.json"
    extra.write_text("new")
    fresh = ac_root.parent / "restored"
    assert archive.restore_fresh(ac_root, digest, fresh) == len(files)
    assert extra.read_text() == "new"
    assert len(list((fresh / "capture-buffer").glob("*.json"))) == 104
    with sqlite3.connect(fresh / archive.PENDING) as c:
        assert c.execute("SELECT value FROM state WHERE key='recovery_floor'").fetchone()[0] > 0
    with sqlite3.connect(fresh / "index.db") as c:
        assert c.execute("SELECT count(*) FROM captures").fetchone()[0] == 104
    with pytest.raises(ValueError):
        archive.restore_fresh(ac_root, digest, fresh)


@pytest.mark.parametrize("problem", ["gap", "pending", "archive", "active", "generation"])
def test_incomplete_coverage_never_releases_floor(ac_root, problem):
    files, digest = prepare(ac_root, gap=problem == "gap", pending=problem == "pending")
    if problem == "archive":
        (ac_root / ".review-archive" / "files" / files[1].name).write_text("bad")
    if problem == "active":
        (ac_root / "config.toml").write_text("[capture]\ncontent_privacy_enabled=true\n")
    if problem == "generation":
        with privacy_pending._db() as c, c:
            c.execute("UPDATE state SET value=9 WHERE key='generation'")
    with pytest.raises(ValueError):
        archive.resolve_floor(ac_root, digest)
    assert privacy_pending.stats()["recovery_floor"] is not None
    assert all(p.exists() for p in files)


def test_seal_interruption_resumes_without_overwriting(ac_root, monkeypatch):
    items = cold(ac_root, 4)
    copy = archive.shutil.copyfileobj
    calls = 0

    def interrupt(source, dest):
        nonlocal calls
        calls += 1
        if calls == 2:
            dest.write(b"partial")
            raise OSError("interrupt")
        return copy(source, dest)

    with monkeypatch.context() as m:
        m.setattr(archive.shutil, "copyfileobj", interrupt)
        with pytest.raises(OSError):
            seal(ac_root)
    assert not (ac_root / ".review-archive/manifest").exists()
    assert len(archive.verified(ac_root, seal(ac_root))["items"]) == len(items)


def test_review_strips_then_evicts_only_archived_content(ac_root, monkeypatch):
    items = cold(ac_root, 6, age=48)
    for p in items:
        stamp = p.stat().st_mtime_ns
        data = json.loads(p.read_text())
        data["visible_text"] = "z" * 300000
        p.write_text(json.dumps(data))
        os.utime(p, ns=(stamp, stamp))
    monkeypatch.setattr(retention, "MAX_ITEMS", 3)
    digest = archive.seal(ac_root, hours=168, image_hours=24, max_mb=1)
    assert archive.review_batch(ac_root, digest)["stripped"] == 3
    assert archive.review_batch(ac_root, digest)["stripped"] == 3
    assert archive.review_batch(ac_root, digest)["evicted"] == 3
    assert not any(archive.review_batch(ac_root, digest).values())
    assert archive.restore_fresh(ac_root, digest, ac_root.parent / "restored") == 6


@pytest.mark.parametrize("change", ["none", "late", "parent", "early", "unfinished", "gap"])
def test_frozen_predecessor_and_independent_generation(ac_root, monkeypatch, change):
    from openchronicle import recovery
    from openchronicle.capture.catalog import backfill

    older_files = cold(ac_root, 2, age=360)
    (ac_root / "config.toml").write_text("[capture]\ncontent_privacy_enabled=false\n")
    start = NOW - timedelta(days=12)
    with fts.cursor() as c:
        c.execute("UPDATE timeline_progress SET scan_end=?", (start.isoformat(),))
    with privacy_pending._db() as c, c:
        c.execute("INSERT INTO state VALUES('recovery_floor',?)", ((start - timedelta(days=10)).timestamp(),))
        c.execute("INSERT INTO state VALUES('expired',2)")
    old_digest = seal(ac_root)
    obs = archive.coverage(ac_root, old_digest)
    assert not obs["eligible"] and {"uncovered_time", "pending_or_loss"} <= set(obs["reasons"])
    frozen = [p.read_bytes() for p in older_files]
    child = ac_root.parent / "child"
    recovery.execute(ac_root, "fork-generation", manifest=old_digest, destination=child)
    with monkeypatch.context() as m:
        m.setenv("OPENCHRONICLE_ROOT", str(child))
        files = cold(child, 6, age=350 if change == "early" else 240)
        (child / "config.toml").write_text("[capture]\ncontent_privacy_enabled=false\n")
        with fts.cursor() as c:
            for p in files:
                backfill(c, p)
            c.execute("INSERT INTO timeline_blocks VALUES('block',?,?,'UTC','[\"ok\"]','[]',6,?)",
                      ((start + timedelta(seconds=int(change == "gap"))).isoformat(), NOW.isoformat(), NOW.isoformat()))
        digest = seal(child)
        assert not any(clean().values())
        if change == "late":
            with privacy_pending._db() as c, c:
                c.execute("INSERT INTO state VALUES('generation',1)")
        if change == "parent":
            with sqlite3.connect(ac_root / archive.PENDING) as c:
                c.execute("UPDATE state SET value=3 WHERE key='expired'")
        if change == "unfinished":
            with fts.cursor() as c:
                c.execute("INSERT INTO classifier_pending_writes VALUES('s','b','operation')")
        if change == "none":
            m.setattr(retention, "MAX_ITEMS", 4)
            assert archive.review_batch(child, digest)["deleted"] == 4
            assert archive.review_batch(child, digest)["deleted"] == 2
            assert retention.status()["blocked"]
            assert archive.restore_fresh(child, digest, child.parent / "rollback") == 6
        else:
            with pytest.raises(ValueError):
                archive.review_batch(child, digest)
            assert all(p.is_file() for p in files)
    assert privacy_pending.stats()["recovery_floor"] is not None
    assert [p.read_bytes() for p in older_files] == frozen
