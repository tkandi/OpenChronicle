"""Evidence required for an isolated, reversible read-path pilot."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from bisect import bisect_left
from contextlib import closing
from datetime import datetime

from ..queue_guard import cold_root
from ..timeline.aggregator import _stem_to_dt
from . import library, offline, retention

PENDING = "private/content-privacy/pending.sqlite3"
QUEUE = "pa-shared-queue/queue.sqlite3"
HOLD = "pa-shared-queue/hold-upstream"
FILES = ("index.db", PENDING, QUEUE, HOLD, ".retention-guard.json")


def _db(file):
    db = sqlite3.connect(file.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    return closing(db)


def _instant(s):
    t = datetime.fromisoformat(s)
    if t.utcoffset() is None:
        raise ValueError("offset required")
    return t.timestamp()


def _coverage(db, keys, now):
    """Reject gaps and overlaps at selected instants. Never infer inactivity."""
    scan, = db.execute("SELECT scan_end FROM timeline_progress WHERE singleton=1").fetchone()
    boundary = _instant(scan)
    if boundary > now:
        return False
    selected = {}
    times = []
    for k, ts in db.execute("SELECT id,timestamp FROM captures"):
        t = _instant(ts)
        times.append(t)
        if k in keys:
            stamp = _stem_to_dt(k)
            if not stamp or stamp.utcoffset() is None or stamp.timestamp() != t:
                return False
            selected[k] = t
    if selected.keys() != set(keys):
        return False
    for table in ("capture_gaps", "capture_versions", "capture_retirements"):
        if any(k in keys for k, in db.execute(f"SELECT id FROM {table}")):
            return False
    times.sort()
    needed = sorted(set(selected.values()))
    covered = set()
    for a, b, n, text in db.execute("SELECT start_time,end_time,capture_count,entries FROM timeline_blocks"):
        lo, hi = _instant(a), _instant(b)
        if hi <= lo:
            return False
        hits = needed[bisect_left(needed, lo):bisect_left(needed, hi)]
        if not hits:
            continue
        entries = json.loads(text)
        if (hi > boundary or not isinstance(entries, list) or not entries or covered.intersection(hits)
                or n != bisect_left(times, hi) - bisect_left(times, lo)):
            return False
        covered.update(hits)
    if covered != set(needed):
        return False
    done = set()
    for start, end, status, mark in db.execute(
            "SELECT start_time,end_time,status,classified_end FROM sessions"):
        lo, hi = _instant(start), _instant(end) if end else float("inf")
        hits = needed[bisect_left(needed, lo):bisect_left(needed, hi)]
        if hits:
            if (status != "reduced" or not mark or _instant(mark) < hi
                    or hi > boundary or done.intersection(hits)):
                return False
            done.update(hits)
    return done == set(needed)


def checkpoint(root, keys, *, queue_digest, now):
    """Missing schema or an unreadable guard can never produce a valid receipt."""
    offline._bound(root)
    if not keys or not isinstance(now, int) or now <= 0:
        raise ValueError("invalid checkpoint")
    cold_root(root, *FILES)
    before = [library._stamp(library._check_file(root / k)) for k in FILES]
    reasons = []
    if retention.status().get("blocked") is not True or retention.status().get("reason") == "invalid":
        reasons.append("invalid_guard")
    with _db(root / PENDING) as db:
        state = dict(db.execute("SELECT key,value FROM state"))
        generation = state.get("generation")
        if (type(generation) not in (int, float) or not 0 <= generation < 2**53
                or int(generation) != generation):
            reasons.append("invalid_generation")
        elif db.execute("SELECT 1 FROM enqueues WHERE generation>? LIMIT 1", (generation,)).fetchone():
            reasons.append("untracked_enqueue")
        if "recovery_floor" in state:
            reasons.append("protected_floor")
        if (db.execute("SELECT 1 FROM pending LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM losses LIMIT 1").fetchone()
                or any(k.startswith("legacy_gap_") for k in state)
                or any(state.get(k, 0) != 0 for k in ("expired", "evicted"))):
            reasons.append("pending_or_loss")
    with _db(root / QUEUE) as db, (root / QUEUE).open("rb") as src:
        digest = hashlib.file_digest(src, "sha256").hexdigest()
        if (digest != queue_digest or db.execute("""
                SELECT 1 FROM jobs j LEFT JOIN delivery d ON d.job_id=j.id
                WHERE d.phase IS NOT 'quarantined' OR d.lease IS NOT NULL LIMIT 1""").fetchone()
                or db.execute("SELECT count(*) FROM jobs").fetchone() !=
                db.execute("SELECT count(*) FROM delivery").fetchone()):
            reasons.append("relay_changed")
    with _db(root / "index.db") as db:
        if db.execute("SELECT 1 FROM classifier_pending_writes LIMIT 1").fetchone():
            reasons.append("unconfirmed")
        if not _coverage(db, keys, now):
            reasons.append("unproved_coverage")
    cold_root(root, *FILES)
    if before != [library._stamp(library._check_file(root / k)) for k in FILES] or os.path.lexists(root / ".pid"):
        raise ValueError("changed checkpoint")
    return dict(reasons=reasons, token=offline._set_digest([before, generation, digest, sorted(keys)]))
