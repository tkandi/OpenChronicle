"""Plan retention as a unit. A hold survives restarts and requires review."""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import paths
from ..timeline.aggregator import _stem_to_dt

MAX_ITEMS = 100
MAX_BYTES = 256 * 1024 * 1024
MAX_ADVANCE = 86400


def atomic(path, raw, original=None):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".retention-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            if original is not None:
                os.utime(name, ns=(original.st_atime_ns, original.st_mtime_ns))
            os.fsync(out.fileno())
        if original is not None and signature(path.lstat()) != signature(original):
            raise OSError("capture changed")
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def signature(st):
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def stripped(p):
    try:
        data = json.loads(p.read_bytes())
    except (ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or not {"screenshot", "screenshots"}.intersection(data):
        return None
    data.pop("screenshot", None)
    data.pop("screenshots", None)
    data["screenshot_stripped"] = True
    return json.dumps(data, ensure_ascii=False).encode()


def _path():
    return paths.root() / ".retention-guard.json"


def status():
    path = _path()
    if path.is_symlink():
        return {"blocked": True, "reason": "invalid"}
    try:
        doc = json.loads(path.read_bytes())
        if doc["blocked"] is True or (doc["blocked"] is False and
                                      math.isfinite(doc["until"]) and "barrier" in doc):
            return doc
    except FileNotFoundError:
        return {}
    except (KeyError, ValueError, OSError, TypeError):
        pass
    return {"blocked": True, "reason": "invalid"}


@dataclass(frozen=True)
class Action:
    path: Path
    stat: os.stat_result
    kind: str


def valid_queue(q):
    if not isinstance(q, dict) or q.get("unavailable"):
        return False
    count = q.get("count", 0)
    if type(count) is not int or count < 0:
        return False
    for key in ("oldest", "recovery_floor"):
        stamp = q.get(key)
        if stamp is not None and (type(stamp) not in (float, int) or not math.isfinite(stamp) or stamp <= 0):
            return False
    if count:
        return (q.get("oldest") is not None and q.get("recovery_floor") is not None
                and q["recovery_floor"] <= q["oldest"] and type(q.get("generation")) is int
                and q["generation"] > 0)
    return q.get("oldest") is None


def block(reason):
    atomic(_path(), json.dumps(dict(blocked=True, reason=reason, affected=0)).encode())


def plan(buf, until, queue, delete_before, strip_before, limit, *, reviewed=False):
    old = status()
    if not valid_queue(queue):
        block("invalid_privacy_state")
        return []
    if reviewed:
        old = {}
    if old.get("blocked"):
        return []
    barriers = [queue[k] for k in ("oldest", "recovery_floor") if queue.get(k) is not None]
    barrier = min(barriers, default=None)
    reason = None
    if (until is None
            or not all(math.isfinite(x) for x in [until, *barriers])):
        reason = "unknown_progress"
    elif old.get("barrier") is not None and barrier is None:
        reason = "barrier_removed"
    else:
        until = min(until, *barriers) if barriers else until
        if until - old.get("until", until) > MAX_ADVANCE:
            reason = "progress_jump"
    actions = {}
    remaining = []
    total = affected = 0
    if not reason:
        for p in sorted(buf.glob("*.json")):
            if p.is_symlink() or not p.is_file():
                reason = "unsafe_file"
                break
            st = p.lstat()
            stamp = _stem_to_dt(p.stem)
            eligible = stamp is not None and stamp.timestamp() < until
            size = st.st_size
            if eligible and st.st_mtime <= delete_before:
                actions[p] = Action(p, st, "deleted")
            else:
                if eligible and strip_before is not None and st.st_mtime <= strip_before:
                    if size > MAX_BYTES:
                        reason = "oversize"
                        break
                    raw = stripped(p)
                    if raw is not None:
                        actions[p] = Action(p, st, "stripped")
                        size = len(raw)
                total += size
                if eligible:
                    remaining.append((st.st_mtime_ns, p, st, size))
            if p in actions:
                affected += st.st_size
            if len(actions) > MAX_ITEMS or affected > MAX_BYTES:
                reason = "bulk"
                break
    if not reason and limit > 0:
        for _, p, st, size in sorted(remaining):
            if total <= limit:
                break
            if p not in actions:
                affected += st.st_size
            actions[p] = Action(p, st, "evicted")
            total -= size
            if len(actions) > MAX_ITEMS or affected > MAX_BYTES:
                reason = "bulk"
                break
    if reviewed and reason == "bulk":
        batch = []
        used = 0
        for action in actions.values():
            if len(batch) >= MAX_ITEMS or used + action.stat.st_size > MAX_BYTES:
                break
            batch.append(action)
            used += action.stat.st_size
        if not batch:
            raise ValueError("single item exceeds the reviewed byte limit")
        block("review_next_batch")
        return batch
    doc = dict(blocked=bool(reason), reason=reason, affected=len(actions),
               bytes=affected, until=None if reason else until, barrier=None if reason else barrier)
    if reviewed and actions:
        block("review_next_batch")
    else:
        atomic(_path(), json.dumps(doc, allow_nan=False).encode())
    return [] if reason else list(actions.values())
