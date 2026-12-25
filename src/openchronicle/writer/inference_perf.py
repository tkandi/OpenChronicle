"""Local numeric timings for OpenChronicle's llama.cpp-compatible inference route.

Each record describes one attempt, including preflight. No prompts, response text,
URLs, model names, headers, identifiers, tool arguments or exception strings.
HTTP residuals include server queueing and serialization, not just transit.
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import time
from contextlib import suppress
from datetime import datetime

from .. import paths
from ..session.store import processing_lock

_FILENAME = "inference-performance.jsonl"
_MAX_BYTES = 5_000_000
_BACKUPS = 3
_STAGE = ("timeline", "reducer", "classifier", "compact")
_PHASE = {
    "/props": "props",
    "/apply-template": "template",
    "/tokenize": "tokenize",
    "/v1/chat/completions": "completion",
}
_PARTS = {
    "connect_tcp": "tcp_ms",
    "start_tls": "tls_ms",
    "send_request_headers": "send_ms",
    "send_request_body": "send_ms",
    "receive_response_body": "receive_ms",
}
_warned = False


def _count(n):
    return n if type(n) is int and 0 <= n <= 2**53 - 1 else None


def _number(n):
    if type(n) not in (int, float) or not 0 <= n <= 1e12 or not math.isfinite(n):
        return None
    return round(n, 3)


def _map(v):
    return v if isinstance(v, dict) else {}


def _counters(usage, timings):
    """Use this response only. Never sample the shared server's last request."""
    total = _count(usage.get("prompt_tokens"))
    cached = _count(timings.get("cache_n"))
    fresh = _count(timings.get("prompt_n"))
    if cached is None:
        cached = _count(_map(usage.get("prompt_tokens_details")).get("cached_tokens"))
    if total is not None:
        if cached is None and fresh is not None:
            cached = total - fresh
        if fresh is None and cached is not None:
            fresh = total - cached
        if cached is not None and (cached > total or cached < 0 or cached + fresh != total):
            cached = fresh = None
    return {
        "input_tokens": total,
        "output_tokens": _count(usage.get("completion_tokens")),
        "cached_tokens": cached,
        "prefill_tokens": fresh,
        "cache_hit_pct": round(100 * cached / total, 4) if total and cached is not None else None,
        "prefill_ms": _number(timings.get("prompt_ms")),
        "generation_ms": _number(timings.get("predicted_ms")),
        "prefill_tps": _number(timings.get("prompt_per_second")),
        "generation_tps": _number(timings.get("predicted_per_second")),
    }


def _append(record: dict):
    # Use a common lock for daemon and CLI writers across rotations.
    raw = (json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n").encode()
    with processing_lock("inference performance log"):
        root = paths.logs_dir()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / _FILENAME
        if path.exists() and path.lstat().st_size + len(raw) > _MAX_BYTES:
            for i in range(_BACKUPS, 0, -1):
                src = path if i == 1 else root / f"{_FILENAME}.{i - 1}"
                if src.exists():
                    src.replace(root / f"{_FILENAME}.{i}")
        fd = os.open(
            path, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise OSError("unsafe log file")
            if stat.S_IMODE(info.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            if os.write(fd, raw) != len(raw):
                raise OSError("incomplete metrics write")
        finally:
            os.close(fd)


class Performance:
    """An allowlisted measurement, independent for each call and format retry."""

    def __init__(self, stage: str, retry: bool, waiting: float):
        self.stage = stage if type(stage) is str and stage in _STAGE else "other"
        self.attempt = 2 if retry else 1
        self.waiting = waiting
        self.phase = "preflight"
        self.outcome = "error"
        self.wake_retries = 0
        self.status = None
        self.checked_tokens = None
        self.counters = _counters({}, {})
        self.http = {name: None for name in _PHASE.values()}
        self.preflight_ms = None
        self.trace_starts = {}
        self.parts = dict.fromkeys(_PARTS.values(), 0.0)
        self.traced = False

    def __enter__(self):
        self.started = time.monotonic()
        return self

    def begin(self, path: str):
        self.phase = _PHASE.get(path, "other")
        self.status = None
        if self.phase == "completion":
            self.preflight_ms = 1000 * (time.monotonic() - self.started)

    def trace(self, event: str, _info):
        # httpcore's event payload can contain requests or credentials. Ignore it.
        parts = event.rsplit(".", 2)
        if len(parts) != 3 or parts[1] not in _PARTS:
            return
        name, state = parts[1:]
        if state == "started":
            self.trace_starts[name] = time.monotonic()
        elif state in ("complete", "failed") and name in self.trace_starts:
            self.traced = True
            self.parts[_PARTS[name]] += 1000 * (time.monotonic() - self.trace_starts.pop(name))

    async def async_trace(self, event: str, info):
        self.trace(event, info)

    def response(self, response):
        self.status = _count(response.status_code)
        # Some transports do not supply elapsed time.
        with suppress(AttributeError, RuntimeError, ValueError):
            self.http[self.phase] = _number(1000 * response.elapsed.total_seconds())

    def result(self, value: dict):
        self.counters = _counters(_map(value.get("usage")), _map(value.get("timings")))
        self.outcome = "invalid_response"

    def _record(self):
        elapsed = (time.monotonic() - self.started) * 1000
        chat = self.http["completion"]
        pp, gen = self.counters["prefill_ms"], self.counters["generation_ms"]
        residual = None
        if None not in (chat, pp, gen) and chat >= pp + gen - 0.2:
            residual = _number(max(0, chat - pp - gen))
        return {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "stage": self.stage,
            "format_attempt": self.attempt,
            "wake_retries": self.wake_retries,
            "phase": self.phase,
            "outcome": self.outcome,
            "http_status": self.status,
            "checked_tokens": _count(self.checked_tokens),
            **self.counters,
            "queue_ms": _number((self.started - self.waiting) * 1000),
            "elapsed_ms": _number(elapsed),
            "preflight_ms": _number(
                self.preflight_ms if self.preflight_ms is not None else elapsed
            ),
            **{f"{key}_http_ms": self.http[key] for key in _PHASE.values()},
            "network_overhead_est_ms": residual,
            **{key: _number(v) if self.traced else None for key, v in self.parts.items()},
        }

    def __exit__(self, exc_type, exc_value, tb):
        global _warned
        try:
            if self.status is not None and self.status >= 400:
                self.outcome = "http_error"
            _append(self._record())
        except Exception:
            # Observability must not interrupt the pipeline or reveal exception text.
            if not _warned:
                _warned = True
                logging.getLogger("openchronicle.writer").warning(
                    "Inference performance log unavailable"
                )
