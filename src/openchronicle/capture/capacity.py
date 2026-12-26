"""Metadata-only pressure and archive health. The sampler has no retention authority."""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import sqlite3
import time
from contextlib import closing
from threading import Event, Lock

from .. import paths
from . import library, retention

GIB = 1024**3
INTERVAL = 300
INVENTORY_INTERVAL = 6 * 3600
_FIELDS = ("files", "logical_bytes", "day_bytes", "week_bytes", "four_week_bytes")
_ARCHIVE = ("archived", "original_bytes", "packed_bytes", "missing_or_wrong_size")
_PASS = ("requested", "checked", "remaining", "verified_at")
_WRITE = ("records", "stored_bytes", "saved_bytes")
_STARTED = None
_LOCK = Lock()
_TOTALS = dict.fromkeys(_WRITE, 0)
_REASONS = {"deployment-safety-hold", "invalid", "invalid_privacy_state", "unknown_progress",
            "barrier_removed", "progress_jump", "unsafe_file", "oversize", "bulk",
            "review_next_batch", "separate_generation", "privacy_changed"}


def note_write(size, saved):
    # Called only after a durable publish. Never retain the image or ID.
    if _STARTED is not None:
        with _LOCK:
            _TOTALS["records"] += 1
            _TOTALS["stored_bytes"] += size
            _TOTALS["saved_bytes"] += saved


def _path():
    return paths.runtime_dir() / "capture-capacity.json"


def _archive(stop):
    if not library.active():
        return dict.fromkeys(_ARCHIVE, 0)
    try:
        if (vault := library.reader()) is not None:
            return None if stop.is_set() else vault.summary()
        with closing(library._db(paths.root())) as db:
            totals = dict.fromkeys(_ARCHIVE, 0)
            for n, (stem, size, packed) in enumerate(db.execute("SELECT stem,size,packed FROM originals")):
                if n % 128 == 0 and stop.wait(.02):
                    return None
                totals["archived"] += 1
                totals["original_bytes"] += size
                totals["packed_bytes"] += packed
                try:
                    obj = library.object_path(paths.root(), stem)
                    missing = library._check_file(obj).st_size != packed
                except OSError:
                    missing = True
                totals["missing_or_wrong_size"] += int(missing)
        return totals
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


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
    return {"sampled": int(now), "archive": _archive(stop), **data}


def level(free):
    for size, state in ((32, "critical"), (64, "reserve"), (100, "low"), (150, "limited")):
        if free < size * GIB:
            return state
    return "normal"


def _valid_numbers(doc, keys):
    return isinstance(doc, dict) and all(type(doc.get(k)) is int and 0 <= doc[k] < 2**63 for k in keys)


def _progress():
    try:
        p = paths.runtime_dir() / "archive-verification.json"
        if p.is_symlink() or p.stat().st_size > 4096:
            return None
        report = json.loads(p.read_bytes())
        if (_valid_numbers(report, _PASS) and report["requested"] == report["checked"]+report["remaining"]
                and report["verified_at"] <= time.time()):
            return {key: report[key] for key in _PASS}
    except (OSError, ValueError, RecursionError):
        pass
    return None


def latest():
    """Return last observed values and a seven-day extrapolation, never approval."""
    try:
        p = _path()
        if p.parent.is_symlink() or p.is_symlink() or p.stat().st_size > 4096:
            return None
        data = json.loads(p.read_bytes())
        if not _valid_numbers(data, ("time", "free")) or not 0 <= time.time()-data["time"] <= 2*INTERVAL:
            return None
        guard = retention.status()
        reason = guard.get("reason")
        out = dict(time=data["time"], free=data["free"], level=level(data["free"]),
                   guard=bool(guard.get("blocked")), archive=None,
                   forecast=None, days_to_reserve=None, writes=None, verification=_progress(),
                   guard_reason=reason if isinstance(reason, str) and reason in _REASONS else None)
        if _valid_numbers(data.get("writes"), _WRITE):
            out["writes"] = {k: data["writes"][k] for k in _WRITE}
        counts = data.get("inventory")
        if (_valid_numbers(counts, (*_FIELDS, "sampled"))
                and 0 <= time.time()-counts["sampled"] <= INVENTORY_INTERVAL+2*INTERVAL):
            out["inventory"] = {k: counts[k] for k in (*_FIELDS, "sampled")}
            archive = counts.get("archive")
            if _valid_numbers(archive, _ARCHIVE):
                out["archive"] = {k: archive[k] for k in _ARCHIVE}
                out["archive"]["logical_saving"] = archive["original_bytes"]-archive["packed_bytes"]
            daily = counts["week_bytes"]/7
            if daily:
                out["days_to_reserve"] = math.floor(max(0, data["free"]-library.RESERVE)/daily)
                out["forecast"] = {str(n): {"added": math.ceil(daily*n),
                                            "free": data["free"]-math.ceil(daily*n)}
                                   for n in (30, 60, 90)}
        return out
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return None


def sample(stop):
    now = int(time.time())
    free = shutil.disk_usage(paths.root()).free
    prior = latest() or {}
    counts = prior.get("inventory")
    if counts:
        counts["archive"] = prior.get("archive")
    if (free >= 100*GIB and (counts is None or now-counts["sampled"] >= INVENTORY_INTERVAL)
            and (not hasattr(os, "getloadavg") or os.getloadavg()[0] < (os.cpu_count() or 1))):
        counts = inventory(stop)
    if stop.is_set():
        return
    p = _path()
    if p.parent.is_symlink():
        raise ValueError("unsafe runtime directory")
    p.parent.mkdir(mode=0o700, exist_ok=True)
    with _LOCK:
        writes = _TOTALS.copy() if _STARTED is not None else None
    retention.atomic(p, json.dumps(dict(time=now, free=free, inventory=counts, writes=writes)).encode())


async def run_forever():
    """A sampling error must never stop the daemon's FIRST_COMPLETED task group."""
    global _STARTED
    stop = Event()
    with _LOCK:
        _TOTALS.update(dict.fromkeys(_WRITE, 0))
        _STARTED = time.time()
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
        _STARTED = None
