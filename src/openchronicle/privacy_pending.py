"""Bounded encrypted capture queue. No uninspected text enters JSON/FTS.

Timestamps, ciphertext lengths and loss counters are the only plain metadata.
The encryption key and identity aliases remain on this Mac.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import content_privacy as privacy
from . import paths, privacy_audit

TTL_SECONDS = 24 * 3600
MAX_BYTES = 128 * 1024 * 1024
MAX_ITEMS = 5000
_RETRY_AT: dict[str, float] = {}


@dataclass(frozen=True)
class QueuedCapture:
    id: str
    timestamp: str
    trigger: dict
    fingerprint: str


def _folder():
    folder = paths.root() / "private" / "content-privacy"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    return folder


@contextmanager
def _db():
    path = _folder() / "pending.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)
    conn = sqlite3.connect(path, timeout=5)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, ts REAL NOT NULL, payload BLOB NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS pending_ts ON pending(ts,id)")
        conn.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS losses (day TEXT NOT NULL, reason TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(day,reason))")
        conn.execute("CREATE TABLE IF NOT EXISTS enqueues (generation INTEGER PRIMARY KEY, ts REAL NOT NULL)")
        conn.commit()
        yield conn
    finally:
        conn.close()


def _crypto():
    with privacy._VAULT_LOCK:
        conn, cipher, key = privacy._vault()
        conn.close()
        return cipher, key


def _bump(conn, key: str, count: int):
    if count:
        conn.execute("INSERT INTO state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=value+excluded.value", (key, count))


def retention_seconds(cfg: Any = None) -> int:
    if cfg is None:
        from .config import load
        cfg = load()
    hours = getattr(getattr(cfg, "capture", cfg), "content_privacy_retention_hours", 24)
    if type(hours) is not int or not 1 <= hours <= 720:
        raise privacy.PrivacyBlocked("invalid_configuration")
    return hours * 3600


def _record_loss(conn, reason: str, start: float, end: float, count: int):
    # These are conservative time bounds, never evidence of inactivity.
    day = datetime.fromtimestamp(start).astimezone().date().isoformat()
    conn.execute("INSERT INTO losses VALUES (?,?,?,?,?) ON CONFLICT(day,reason) DO UPDATE SET start=min(start,excluded.start),end=max(end,excluded.end),count=count+excluded.count",
                 (day, reason, start, end, count))


def _expire(conn, cfg: Any = None):
    cutoff = time.time() - retention_seconds(cfg)
    for count, start, end in conn.execute("SELECT count(*),min(ts),max(ts) FROM pending WHERE ts<? GROUP BY date(ts,'unixepoch')", (cutoff,)).fetchall():
        _record_loss(conn, "expired", start, end, count)
    removed = conn.execute("DELETE FROM pending WHERE ts < ?", (cutoff,)).rowcount
    _bump(conn, "expired", removed)


def prune(cfg: Any = None):
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire(conn, cfg)


def stage(payload: dict, cfg: Any) -> QueuedCapture:
    """Persist before any detector call; remove known secrets before encryption."""
    try:
        with privacy_audit.scope("capture", "prefilter"):
            safe = privacy.sanitize_payload(privacy.capture_projection(payload), cfg, _local_only=True)
        timestamp = safe["timestamp"]
        stamp = datetime.fromisoformat(timestamp).timestamp()
        cipher, key = _crypto()
        raw = json.dumps(safe, ensure_ascii=False, sort_keys=True).encode()
        if len(raw) > privacy.MAX_WIRE_BYTES:
            raise privacy.PrivacyBlocked("payload_too_large")
        identifier = hmac.new(key, raw, hashlib.sha256).hexdigest()
        encrypted = cipher.encrypt(raw)
        with _db() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _expire(conn, cfg)
            inserted = conn.execute("INSERT OR IGNORE INTO pending VALUES (?, ?, ?)", (identifier, stamp, encrypted)).rowcount
            if inserted:
                _bump(conn, "generation", 1)
                conn.execute("INSERT INTO enqueues SELECT value,? FROM state WHERE key='generation'", (stamp,))
                conn.execute("DELETE FROM enqueues WHERE generation <= (SELECT value FROM state WHERE key='generation')-?", (MAX_ITEMS,))
                conn.execute("INSERT INTO state VALUES ('recovery_floor', ?) ON CONFLICT(key) DO UPDATE SET value=min(value,excluded.value)", (stamp,))
            count, size = conn.execute("SELECT count(*), coalesce(sum(length(payload)),0) FROM pending").fetchone()
            evicted = 0
            while count > MAX_ITEMS or size > MAX_BYTES:
                oldest, length, lost_ts = conn.execute("SELECT id,length(payload),ts FROM pending ORDER BY ts,id LIMIT 1").fetchone()
                _record_loss(conn, "capacity", lost_ts, lost_ts, 1)
                conn.execute("DELETE FROM pending WHERE id=?", (oldest,))
                count, size, evicted = count - 1, size - length, evicted + 1
            _bump(conn, "evicted", evicted)
        from .capture.scheduler import _content_fingerprint
        trigger = safe.get("trigger") or {}
        # Session activity may proceed offline, but cannot receive original text.
        return QueuedCapture(identifier, timestamp,
                             {k: trigger[k] for k in ("bundle_id", "event_type") if k in trigger},
                             _content_fingerprint(safe))
    except privacy.PrivacyBlocked:
        raise
    except Exception:
        raise privacy.PrivacyBlocked("vault_unavailable") from None


def discard(identifier: str):
    with _db() as conn, conn:
        conn.execute("DELETE FROM pending WHERE id=?", (identifier,))


def contains(identifier: str | None) -> bool:
    with _db() as conn:
        return conn.execute("SELECT 1 FROM pending WHERE id=?", (identifier,)).fetchone() is not None


def stats(cfg: Any = None) -> dict:
    """Inspect queue metadata without expiring records as a side effect."""
    with _db() as conn, conn:
        return _stats(conn, cfg)


def saved_stats(cfg: Any = None) -> dict:
    """Report existing queue history while disabled, without creating or pruning a vault."""
    path = paths.root() / "private" / "content-privacy" / "pending.sqlite3"
    try:
        path.stat()
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            return _stats(conn, cfg)
    except FileNotFoundError:
        return {}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {"unavailable": True}


def _stats(conn, cfg):
    ttl = retention_seconds(cfg)
    count, size, oldest = conn.execute("SELECT count(*),coalesce(sum(length(payload)),0),min(ts) FROM pending").fetchone()
    state = dict(conn.execute("SELECT key,value FROM state"))
    expiring = conn.execute("SELECT count(*) FROM pending WHERE ts<=?", (time.time()-ttl+6*3600,)).fetchone()[0]
    losses = [dict(zip(("start", "end", "count", "reason"), row, strict=True)) for row in conn.execute("SELECT start,end,count,reason FROM losses ORDER BY end DESC LIMIT 30")]
    located = conn.execute("SELECT coalesce(sum(count),0) FROM losses").fetchone()[0]
    return {"count": count, "bytes": size, "oldest": oldest,
            "expired": int(state.get("expired", 0)), "evicted": int(state.get("evicted", 0)),
            "recovery_floor": state.get("recovery_floor"), "generation": int(state.get("generation", 0)),
            "retention_hours": ttl // 3600, "max_items": MAX_ITEMS, "max_bytes": MAX_BYTES,
            "oldest_age_seconds": max(0, time.time()-oldest) if oldest is not None else None,
            "next_expiry": oldest+ttl if oldest is not None else None,
            "expiring_within_6h": expiring, "loss_ranges": losses,
            "historical_loss_window": ({"start": state["legacy_gap_start"], "end": state["legacy_gap_end"]}
                                       if "legacy_gap_start" in state and "legacy_gap_end" in state else None),
            "unlocated_losses": max(0, int(state.get("expired", 0)+state.get("evicted", 0))-located)}


def loss_notice(start: datetime, end: datetime) -> str:
    with _db() as conn:
        count = conn.execute("SELECT coalesce(sum(count),0) FROM losses WHERE start<? AND end>=?", (end.timestamp(), start.timestamp())).fetchone()[0]
        legacy = dict(conn.execute("SELECT key,value FROM state WHERE key IN ('legacy_gap_start','legacy_gap_end')"))
    if not count:
        if (legacy.get("legacy_gap_start", float("inf")) < end.timestamp()
                and legacy.get("legacy_gap_end", float("-inf")) >= start.timestamp()):
            return "采集覆盖可能不完整：本时段处于曾发生记录过期的服务中断范围，历史缺口的精确位置未知；不能据此推断没有活动。"
        return ""
    return "采集覆盖不完整：本时段与队列记录丢失区间重叠；缺失内容无法重建，不能据此推断没有活动。"


def assert_ready_before(end: datetime, *, include_recovery: bool = False):
    state = stats()
    oldest = state.get("oldest")
    if oldest is not None and oldest < end.timestamp():
        raise privacy.PrivacyBlocked("detector_unavailable")
    floor = state.get("recovery_floor")
    if include_recovery and floor is not None and floor < end.timestamp():
        raise privacy.PrivacyBlocked("detector_unavailable")


def finish_recovery(end: datetime, *, generation: int | None = None, complete: bool = True,
                    start: datetime | None = None):
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        current = dict(conn.execute("SELECT key,value FROM state"))
        floor = current.get("recovery_floor")
        if generation is None or generation > current.get("generation", 0) or floor is None:
            return
        if complete and (start is None or start.timestamp() > floor or start >= end):
            return
        target = end.timestamp()
        if generation is not None and current.get("generation", 0) != generation:
            count, changed_from = conn.execute("SELECT count(*),min(ts) FROM enqueues WHERE generation>?", (generation,)).fetchone()
            if count != current.get("generation", 0)-generation:
                return  # An untracked/older writer requires a fresh snapshot.
            target = min(target, changed_from)
        oldest = conn.execute("SELECT min(ts) FROM pending").fetchone()[0]
        if oldest is not None:
            target = min(target, oldest)
        if complete and target >= end.timestamp():
            conn.execute("DELETE FROM state WHERE key='recovery_floor' AND value < ?", (end.timestamp(),))
        else:
            conn.execute("UPDATE state SET value=? WHERE key='recovery_floor' AND value<?", (target, target))
        if generation is not None:
            conn.execute("DELETE FROM enqueues WHERE generation<=?", (generation,))


def drain(cfg: Any, write: Callable, *, limit: int = 8) -> list:
    """Ordered, cross-process serialized replay; ack after atomic JSON write.

    Interrupted replay uses the same capture timestamp/file and FTS upsert.
    No callback replays old activity into the current live session.
    """
    if not privacy.enabled(cfg):
        return []
    prune(cfg)
    if not stats(cfg)["count"]:
        return []
    root = str(paths.root())
    if time.monotonic() < _RETRY_AT.get(root, 0):
        return []
    fd = os.open(_folder() / "pending.lock", os.O_CREAT | os.O_RDWR, 0o600)
    written = []
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        try:
            privacy._rpc({"op": "health"}, min(2.0, privacy._timeout(cfg)), cfg)
        except privacy.PrivacyBlocked:
            _RETRY_AT[root] = time.monotonic() + 15
            return []
        cipher, _ = _crypto()
        for _ in range(limit):
            with _db() as conn:
                row = conn.execute("SELECT id,payload FROM pending ORDER BY ts,id LIMIT 1").fetchone()
            if row is None:
                break
            identifier, encrypted = row
            try:
                capture = json.loads(cipher.decrypt(encrypted))
                safe = privacy.sanitize_capture(capture, cfg)
                written.append(write(safe))
            except privacy.PrivacyBlocked:
                _RETRY_AT[root] = time.monotonic() + 15
                break
            except Exception:
                # Corruption and disk failures also block; never skip an item.
                privacy._record_state("vault_unavailable")
                break
            discard(identifier)
        return written
    finally:
        os.close(fd)


@contextmanager
def retention_barrier(expected):
    """Fence the final mutation, not the expensive filesystem planning pass.

    The same immediate transaction is required by enqueue, drain and recovery.
    Generation catches an enqueue that has already drained again.
    """
    with _db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        actual = _stats(conn, None)
        keys = ("count", "oldest", "recovery_floor", "generation", "expired", "evicted")
        yield not expected.get("unavailable") and all(expected.get(k) == actual.get(k) for k in keys)
