import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from openchronicle import paths, privacy_pending
from openchronicle.capture import scheduler

NOW = datetime(2026, 2, 1, tzinfo=timezone.utc)


def put(i=0, content="x"):
    t = NOW - timedelta(days=3, seconds=i)
    p = paths.capture_buffer_dir() / (scheduler._safe_filename(t.isoformat()) + ".json")
    p.write_text(json.dumps({"timestamp": t.isoformat(), "screenshot": content}))
    os.utime(p, (t.timestamp(), t.timestamp()))
    return p


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(scheduler.time, "time", NOW.timestamp)


@pytest.mark.parametrize("kind", ["ttl", "screenshots", "size"])
def test_whole_plan_stops_before_first_mutation(ac_root, kind):
    paths0 = [put(i, "x" * 18000) for i in range(180)]
    before = [p.read_bytes() for p in paths0]
    result = scheduler.cleanup_buffer(1 if kind == "ttl" else 168, NOW.isoformat(),
                                      screenshot_retention_hours=24 if kind == "screenshots" else None,
                                      max_mb=1 if kind == "size" else 0)
    assert not any(result.values())
    assert all(p.read_bytes() == old for old, p in zip(before, paths0, strict=True))
    from openchronicle.capture.retention import status
    assert status()["blocked"] and status()["affected"] > 0
    assert "screenshot\"" not in json.dumps(status())


def test_jump_and_disappearing_barrier_are_sticky(ac_root, monkeypatch):
    path = put()
    barrier = {"recovery_floor": NOW.timestamp() - 4 * 86400}
    monkeypatch.setattr(privacy_pending, "stats", lambda: barrier)
    scheduler.cleanup_buffer(1, NOW.isoformat())
    assert path.is_file()
    barrier.clear()
    for _ in range(2):
        scheduler.cleanup_buffer(1, NOW.isoformat())
        assert path.is_file()


def test_watermark_jump_alone_does_not_authorize_removal(ac_root):
    p = put()
    scheduler.cleanup_buffer(1, (NOW - timedelta(days=8)).isoformat())
    scheduler.cleanup_buffer(1, NOW.isoformat())
    assert p.is_file()


def test_strip_preserves_age_and_is_atomic(ac_root, monkeypatch):
    path = put()
    raw, mtime = path.read_bytes(), path.stat().st_mtime_ns
    replace = os.replace

    def fail(src, dest):
        if str(dest) == str(path):
            raise OSError("simulated interruption")
        return replace(src, dest)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", fail)
        assert not scheduler._strip_screenshot_inplace(path)
        assert path.read_bytes() == raw
    assert scheduler._strip_screenshot_inplace(path)
    assert path.stat().st_mtime_ns == mtime
    assert json.loads(path.read_text())["screenshot_stripped"]
