"""Evidence gates for an offline rehearsal. No state mutation or deletion API."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .observations import DAY, GIB

WINDOW = 300
MIN_SAMPLES = 30


@dataclass(frozen=True)
class Window:
    end: int
    capture_ms: float
    search_ms: float
    cold_ms: float
    min_samples: int  # minimum across capture, search and cold reads
    free: int
    available: bool
    equivalent: bool
    protected: bool


@dataclass(frozen=True)
class Review:
    elapsed: int
    through: int
    day: bool
    shadow: bool
    fortnight: bool
    reasons: tuple[str, ...]


def _positive(value):
    return type(value) in (float, int) and 0 < value < 10**12 and math.isfinite(value)


def review(windows, *, start, now, capture_ms, search_ms):
    """Reject stale, discontinuous, undersampled or degraded shadow traces."""
    if (not all(type(n) is int and n > 0 for n in (start, now)) or now < start
            or not _positive(capture_ms) or not _positive(search_ms)):
        raise ValueError("invalid comparison baseline")
    cursor = start
    flags = set()
    slow = [0, 0]
    for item in windows:
        if type(item.end) is not int or item.end != cursor + WINDOW or item.end > now:
            flags.add("discontinuous")
            break
        cursor = item.end
        if item.available is not True:
            flags.add("unavailable")
        if item.equivalent is not True or item.protected is not True:
            flags.add("unsafe")
        if type(item.free) is not int or item.free < 100 * GIB:
            flags.add("space")
        metrics = (item.capture_ms, item.search_ms, item.cold_ms)
        if (type(item.min_samples) is not int or item.min_samples < MIN_SAMPLES
                or not all(_positive(x) for x in metrics)):
            flags.add("insufficient")
            continue
        for i, limit in enumerate((capture_ms, search_ms)):
            slow[i] = slow[i] + 1 if metrics[i] > limit * 1.1 else 0
            if slow[i] >= 2:
                flags.add("latency")
        if item.cold_ms > 100:
            flags.add("cold_latency")
    if now - cursor >= WINDOW or cursor == start:
        flags.add("stale")
    elapsed = cursor - start
    return Review(elapsed, cursor, not flags and elapsed >= DAY, not flags and elapsed >= 3 * DAY,
                  not flags and elapsed >= 14 * DAY, tuple(sorted(flags)))


def exit_review(trace, *, restores, independent, measured_net, unique, unresolved):
    """List outstanding requirements, even after simulated success.

    Restores are independent drill receipt IDs. A live exit cannot be approved
    here. Evaluate program data and backup candidates separately.
    """
    reasons = set(trace.reasons)
    if not trace.fortnight:
        reasons.add("rollback_period")
    if independent is not True:
        reasons.add("independent_copy")
    if (not isinstance(restores, (list, tuple)) or any(not isinstance(x, str) or not x.strip()
                                                       for x in restores)
            or len({x.strip() for x in restores}) < 2):
        reasons.add("second_restore")
    if unique is not False or unresolved is not False:
        reasons.add("protected_evidence")
    if type(measured_net) is not int or measured_net <= 0:
        reasons.add("no_positive_measurement")
    return dict(dry_run=True, may_remove=False, reasons=sorted(reasons | {"separate_authorization"}))
