"""Bounded privacy-check metadata. Never accepts text, paths, URLs or secrets."""
from __future__ import annotations

import contextvars
import json
import math
import os
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import contextmanager

from . import paths

SOURCES = frozenset({"capture", "llm_input", "llm_output", "mcp", "cli", "test", "reader", "other"})
STAGES = frozenset({"timeline", "reducer", "classifier", "compact", "prefilter", "storage",
                   "list_memories", "read_memory", "search", "recent_activity", "get_schema",
                   "read_recent_capture", "search_captures", "current_context", "local_view", "other"})
RESULTS = frozenset({"ok", "detector_busy", "inspection_timeout", "inspection_failed", "detector_unavailable",
                    "invalid_response", "payload_too_large", "unsupported_payload", "image_not_inspected",
                    "vault_unavailable", "invalid_configuration", "policy_blocked", "scope_unavailable", "scope_changed"})
LABELS = frozenset({"account_number", "private_address", "private_email", "private_person",
                   "private_phone", "private_url", "private_date", "secret"})
MAX_EVENTS = 50_000
RETENTION_SECONDS = 7 * 24 * 3600
_SCOPE = contextvars.ContextVar("privacy_audit_scope", default=("other", "other", ""))
_EVENT = contextvars.ContextVar("privacy_audit_event", default=None)


@contextmanager
def scope(source: str, stage: str = "other", *, trace_id: str = ""):
    trace = trace_id if len(trace_id) == 32 and all(c in "0123456789abcdef" for c in trace_id) else uuid.uuid4().hex
    token = _SCOPE.set((source if source in SOURCES else "other", stage if stage in STAGES else "other", trace))
    try:
        yield trace
    finally:
        _SCOPE.reset(token)


def _connect():
    folder = paths.root() / "private" / "content-privacy"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / "requests.sqlite3"
    fd = os.open(target, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    os.chmod(target, 0o600)
    conn = sqlite3.connect(target, timeout=0.3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, started REAL NOT NULL, source TEXT NOT NULL, stage TEXT NOT NULL, component TEXT NOT NULL, chars INTEGER NOT NULL, duration_ms REAL NOT NULL, server_ms REAL, result TEXT NOT NULL, labels TEXT NOT NULL, cache_hit INTEGER)")
    conn.execute("CREATE INDEX IF NOT EXISTS requests_started ON requests(started)")
    conn.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value REAL NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO metadata VALUES ('created', ?)", (time.time(),))
    conn.commit()
    return conn


def _number(value, *, maximum=10_000_000):
    try:
        return min(maximum, max(0, value)) if type(value) in (int, float) and math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


@contextmanager
def _db():
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def annotate(**values):
    event = _EVENT.get()
    if event is None:
        return
    for key in ("chars", "server_ms"):
        if key in values and (number := _number(values[key])) is not None:
            event[key] = int(number) if key == "chars" else round(number, 2)
    if type(values.get("cache_hit")) is bool:
        event["cache_hit"] = int(values["cache_hit"])
    if isinstance(values.get("labels"), dict):
        event["labels"] = {k: min(v, 100_000) for k, v in values["labels"].items()
                           if k in LABELS and type(v) is int and v > 0}


@contextmanager
def check(*, local_only: bool = False):
    source, stage, trace = _SCOPE.get()
    event = dict(id=uuid.uuid4().hex, trace_id=trace or uuid.uuid4().hex,
                 started=time.time(), source=source, stage=stage,
                 component="rules" if local_only else "detector", chars=0,
                 server_ms=None, result="ok", labels={}, cache_hit=None)
    token = _EVENT.set(event)
    started = time.monotonic()
    try:
        yield
    except Exception as exc:
        code = getattr(exc, "code", "inspection_failed")
        event["result"] = code if code in RESULTS else "inspection_failed"
        raise
    finally:
        _EVENT.reset(token)
        event["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
        _record(event)


def _record(event):
    """Statistics failing must never disable inspection or release plaintext."""
    try:
        with _db() as conn:
            conn.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                event["id"], event["trace_id"], event["started"], event["source"], event["stage"],
                event["component"], event["chars"], event["duration_ms"], event["server_ms"],
                event["result"], json.dumps(event["labels"]), event["cache_hit"],
            ))
            last = conn.execute("SELECT value FROM metadata WHERE key='pruned'").fetchone()
            if last is None or time.time() - last[0] > 60:
                conn.execute("DELETE FROM requests WHERE started < ?", (time.time() - RETENTION_SECONDS,))
                conn.execute("DELETE FROM requests WHERE id IN (SELECT id FROM requests ORDER BY started DESC LIMIT -1 OFFSET ?)", (MAX_EVENTS,))
                conn.execute("INSERT OR REPLACE INTO metadata VALUES ('pruned', ?)", (time.time(),))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass


def history(*, hours: int = 24, source: str = "all", result: str = "all", limit: int = 50, offset: int = 0) -> dict:
    hours = hours if hours in (1, 24, 168) else 24
    limit, offset = min(100, max(1, limit)), min(50_000, max(0, offset))
    where, args = ["started >= ?"], [time.time() - hours * 3600]
    if source in SOURCES:
        where.append("source=?")
        args.append(source)
    if result == "blocked":
        where.append("result!='ok'")
    elif result in RESULTS:
        where.append("result=?")
        args.append(result)
    try:
        with _db() as conn:
            clause = " AND ".join(where)
            total = conn.execute("SELECT count(*) FROM requests WHERE " + clause, args).fetchone()[0]
            rows = conn.execute("SELECT * FROM requests WHERE " + clause + " ORDER BY started DESC,id DESC LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
        data = []
        for row in rows:
            item = dict(row)
            item["labels"] = json.loads(item["labels"])
            data.append(item)
        return {"available": True, "items": data, "total": total, "offset": offset, "limit": limit}
    except (OSError, sqlite3.Error, ValueError):
        return {"available": False, "items": [], "total": None, "error": "statistics_unavailable"}


def summary(*, hours: int = 24) -> dict:
    hours = hours if hours in (1, 24, 168) else 24
    cutoff = time.time() - hours * 3600
    try:
        with _db() as conn:
            created = conn.execute("SELECT value FROM metadata WHERE key='created'").fetchone()[0]
            rows = conn.execute("SELECT source,component,result,duration_ms,chars,labels,cache_hit,started FROM requests WHERE started>=? ORDER BY started", (cutoff,)).fetchall()
        requests = [r for r in rows if r["component"] == "detector"]
        durations = sorted(r["duration_ms"] for r in requests if r["result"] == "ok")
        labels: Counter = Counter()
        for row in rows:
            labels.update(json.loads(row["labels"]))
        bucket_seconds = 60 if hours == 1 else (3600 if hours == 24 else 21600)
        buckets = {}
        for row in requests:
            stamp = int(row["started"] // bucket_seconds) * bucket_seconds
            bucket = buckets.setdefault(stamp, {"time": stamp, "ok": 0, "blocked": 0})
            bucket["ok" if row["result"] == "ok" else "blocked"] += 1
        return {"available": True, "since": created, "hours": hours, "requests": len(requests),
                "rule_checks": len(rows) - len(requests),
                "blocked": sum(r["result"] != "ok" for r in requests),
                "characters": sum(r["chars"] for r in requests),
                "p50_ms": durations[len(durations)//2] if durations else None,
                "p95_ms": durations[min(len(durations)-1, int(len(durations)*.95))] if durations else None,
                "cache_hits": sum(r["cache_hit"] == 1 for r in requests),
                "sources": dict(Counter(r["source"] for r in requests)),
                "results": dict(Counter(r["result"] for r in requests)),
                "labels": dict(labels), "buckets": list(buckets.values()), "retention_days": 7,
                "stores_content": False}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {"available": False, "error": "statistics_unavailable", "stores_content": False}
