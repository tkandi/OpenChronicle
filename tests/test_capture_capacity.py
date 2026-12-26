import asyncio
import json
import os
from threading import Event
from types import SimpleNamespace

import pytest

from openchronicle import paths
from openchronicle.capture import capacity


@pytest.mark.parametrize("gb,level", [(31, "critical"), (32, "reserve"), (64, "low"),
                                       (100, "limited"), (150, "normal")])
def test_capacity_without_bodies_or_cleanup(ac_root, monkeypatch, gb, level):
    buf = paths.capture_buffer_dir()
    path = buf / "never-print-this.json"
    path.write_bytes(b"opaque")
    (buf / "other.json").symlink_to(path)
    guard = ac_root / ".retention-guard.json"
    guard.write_bytes(b"preserve")
    monkeypatch.setattr(capacity.shutil, "disk_usage", lambda _: SimpleNamespace(free=gb*2**30))
    monkeypatch.setattr(os, "getloadavg", lambda: (0, 0, 0), raising=False)
    capacity.sample(Event())
    data = capacity.latest()
    assert data["level"] == level
    if gb >= 100:
        assert data["inventory"]["files"] == 1
        assert data["inventory"]["week_bytes"] == 6
    else:
        assert "inventory" not in data
    monkeypatch.setattr(capacity, "inventory", lambda stop: pytest.fail("rescan"))
    capacity.sample(Event())
    assert guard.read_bytes() == b"preserve" and path.read_bytes() == b"opaque"
    assert "never-print" not in json.dumps(data)
    for n in (-1, capacity.INTERVAL * 2 + 2):
        monkeypatch.setattr(capacity.time, "time", lambda: data["time"] + n)
        assert capacity.latest() is None


def test_sample_error_keeps_scheduler_running(monkeypatch):
    calls = []
    def broken(stop):
        calls.append(stop)
        raise OSError
    async def sleep(delay):
        if len(calls) == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(capacity, "sample", broken)
    monkeypatch.setattr(capacity.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(capacity.run_forever())
    assert len(calls) == 2 and calls[0].is_set()


def test_forecast_and_explicit_unknowns(ac_root, monkeypatch):
    import time

    monkeypatch.setattr(capacity.shutil, "disk_usage", lambda _: SimpleNamespace(free=160*2**30))
    monkeypatch.setattr(os, "getloadavg", lambda: (0, 0, 0), raising=False)
    (ac_root / ".retention-guard.json").write_text('{"blocked":true,"reason":"sensitive"}')
    path = paths.capture_buffer_dir() / "sample.json"
    path.write_bytes(b"1"*700)
    capacity.sample(Event())
    view = capacity.latest()
    assert view["forecast"]["30"]["added"] == 3000
    assert view["forecast"]["60"]["free"] == 160*2**30 - 6000
    assert view["forecast"]["90"]["added"] == 9000
    assert view["guard"] and view["guard_reason"] is None and view["verification"] is None
    assert view["writes"] is None
    assert "sensitive" not in json.dumps(view)
    report = paths.runtime_dir() / "archive-verification.json"
    report.write_text(json.dumps(dict(requested=3, checked=1, remaining=2, verified_at=int(time.time()))))
    assert capacity.latest()["verification"]["remaining"] == 2
    report.write_text("{}")
    assert capacity.latest()["verification"] is None
    (ac_root / "capture-archive").mkdir()
    assert capacity._archive(Event()) is None


def test_only_post_publish_savings_are_counted(ac_root, monkeypatch):
    from openchronicle.capture import scheduler, wire

    monkeypatch.setattr(capacity, "_STARTED", 1)
    monkeypatch.setattr(capacity, "_TOTALS", dict.fromkeys(capacity._WRITE, 0))
    pic = {"image_base64": "A"*4096}
    data = {"timestamp": "2026-12-03T00:00:01+00:00", "screenshots": [pic], "screenshot": pic}
    p = scheduler._write_capture(data)
    assert scheduler._write_capture(data) == p
    capacity.sample(Event())
    report = capacity.latest()["writes"]
    assert report["records"] == 1
    assert report["stored_bytes"] == p.stat().st_size
    assert report["saved_bytes"] + report["stored_bytes"] == len(wire.legacy(p.read_bytes()))
