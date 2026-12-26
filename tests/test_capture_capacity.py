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
