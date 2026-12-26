"""Low-priority metadata sampling. No bodies, network calls or retention actions."""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import time
from threading import Event

from .. import paths
from . import library, retention

GIB = 1024**3
INTERVAL = 300
INVENTORY_INTERVAL = 6 * 3600
_FIELDS = ("files", "logical_bytes", "day_bytes", "week_bytes", "four_week_bytes")


def _path():
    return paths.runtime_dir() / "capture-capacity.json"


def inventory(stop: Event):
    buf = paths.capture_buffer_dir()
    if buf.is_symlink():
        raise ValueError("unsafe buffer")
    now = time.time()
    data = dict.fromkeys(_FIELDS, 0)
    with os.scandir(buf) as files:
        for i, item in enumerate(files):
            if i % 256 == 0 and stop.wait(.02):
                return None
            if not item.name.endswith(".json") or not item.is_file(follow_symlinks=False):
                continue
            try:
                st = item.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            data["files"] += 1
            data["logical_bytes"] += st.st_size
            age = now - st.st_mtime
            if age < 0:
                continue
            for days, key in ((1, "day_bytes"), (7, "week_bytes"), (28, "four_week_bytes")):
                if age < days * 86400:
                    data[key] += st.st_size
    return {"sampled": int(now), **data}


def level(free):
    for size, state in ((32, "critical"), (64, "reserve"), (100, "low"), (150, "limited")):
        if free < size * GIB:
            return state
    return "normal"


def _valid_numbers(doc, keys):
    return isinstance(doc, dict) and all(type(doc.get(k)) is int and doc[k] >= 0 for k in keys)


def latest():
    """Never use a stale capacity sample to authorize work."""
    try:
        p = _path()
        if p.is_symlink() or p.stat().st_size > 4096:
            return None
        data = json.loads(p.read_bytes())
        if not _valid_numbers(data, ("time", "free")) or not 0 <= time.time()-data["time"] <= 2*INTERVAL:
            return None
        out = dict(time=data["time"], free=data["free"], level=level(data["free"]))
        counts = data.get("inventory")
        if (_valid_numbers(counts, (*_FIELDS, "sampled"))
                and 0 <= time.time()-counts["sampled"] <= INVENTORY_INTERVAL+2*INTERVAL):
            out["inventory"] = {k: counts[k] for k in (*_FIELDS, "sampled")}
            daily = counts["week_bytes"]/7
            if daily:
                out["days_to_reserve"] = math.floor(max(0, data["free"]-library.RESERVE)/daily)
        return out
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return None


def sample(stop):
    now = int(time.time())
    free = shutil.disk_usage(paths.root()).free
    counts = (latest() or {}).get("inventory")
    if (free >= 100*GIB and (counts is None or now-counts["sampled"] >= INVENTORY_INTERVAL)
            and (not hasattr(os, "getloadavg") or os.getloadavg()[0] < (os.cpu_count() or 1))):
        counts = inventory(stop)
    if stop.is_set():
        return
    p = _path()
    if p.parent.is_symlink():
        raise ValueError("unsafe runtime directory")
    p.parent.mkdir(mode=0o700, exist_ok=True)
    retention.atomic(p, json.dumps(dict(time=now, free=free, inventory=counts)).encode())


async def run_forever():
    """A sampling error must never stop the daemon's FIRST_COMPLETED task group."""
    stop = Event()
    try:
        await asyncio.sleep(5)
        while True:
            try:
                await asyncio.to_thread(sample, stop)
            except Exception:
                from ..logger import get
                get("openchronicle.capacity").warning("Capacity sampling unavailable")
            await asyncio.sleep(INTERVAL)
    finally:
        stop.set()
