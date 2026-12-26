"""Rolling hot layout planning; no retention, move or deletion authority."""
from __future__ import annotations

import hashlib
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType

from ..timeline.aggregator import _stem_to_dt
from . import catalog, library, observations, transfer
from .. import paths
from ..queue_guard import cold_root

WEEK = 7 * observations.DAY
PILOT_AGE = 28 * observations.DAY
PILOT_COUNT = 20
PILOT_BYTES = 32 << 20


@dataclass(frozen=True)
class Original:
    digest: str
    size: int
    modified_ns: int


@dataclass(frozen=True)
class Layout:
    revision: str
    boundary: int
    cold: frozenset
    hot: frozenset
    gaps: frozenset
    reasons: object


def _second(stamp):
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        raise ValueError("expected an aware cutoff")
    return int(stamp.astimezone(timezone.utc).timestamp())


def partition(vault, originals, *, indexed, gaps, protected, now):
    """Both the capture clock and file clock must clear the rolling window.

    A placement simulation is not an eligibility decision. The protected source
    tree stays intact, including any records not covered by a pinned set.
    """
    cutoff = _second(now) - WEEK
    gaps = frozenset(gaps)
    ids = set(originals)
    protected = set(protected)
    if (set(indexed) != ids | gaps or ids & gaps or not vault.records.keys() <= ids
            or not protected <= ids | gaps):
        raise ValueError("identity inventory mismatch")
    vault.check()
    reasons = Counter()
    cold = set()
    for stem, source in originals.items():
        transfer._restore_name(stem)
        header = vault.records.get(stem)
        stamp = _stem_to_dt(stem)
        if header and (source.digest, source.size) != header.row[:2]:
            raise ValueError("conflicting version")
        if stem in protected:
            reasons["protected"] += 1
        elif header is None:
            reasons["not_in_set"] += 1
        elif (stamp is None or stamp.utcoffset() is None or type(source.modified_ns) is not int
              or source.modified_ns <= 0 or header.row[3] <= 0):
            reasons["unknown_time"] += 1
        elif (_second(stamp) >= cutoff or max(header.row[3], source.modified_ns) >= cutoff * 10**9):
            reasons["recent"] += 1
        else:
            cold.add(stem)
    return Layout(vault.revision, cutoff, frozenset(cold), frozenset(ids - cold), gaps,
                  MappingProxyType(dict(reasons)))


def pilot(layout, originals, vault):
    """Oldest eligible pilot candidates. Still needs separate dependency checks."""
    if vault.revision != layout.revision:
        raise ValueError("stale layout")
    limit = layout.boundary + WEEK - PILOT_AGE
    candidates = sorted((_second(_stem_to_dt(k)), k) for k in layout.cold)
    plan = {}
    used = 0
    for stamp, key in candidates:
        item = originals[key]
        row = vault.records[key].row
        if (item.digest, item.size) != row[:2]:
            raise ValueError("changed candidate")
        if stamp >= limit:
            break
        if max(row[3], item.modified_ns) >= limit * 10**9 or item.size > PILOT_BYTES:
            continue
        if used + item.size > PILOT_BYTES or len(plan) >= PILOT_COUNT:
            break
        used += item.size
        plan[key] = item.digest
    return plan


def compare(vault, originals, keys, stop):
    """Shadow read one immutable batch. On failure, return no completion token."""
    root = cold_root(paths.root())
    if os.path.lexists(root / ".pid"):
        raise ValueError("offline comparison required")
    keys = tuple(keys)
    if not 0 < len(keys) <= library.MAX_ITEMS or len(set(keys)) != len(keys):
        raise ValueError("invalid comparison batch")
    rows = []
    size = 0
    for stem in keys:
        source = originals[stem]
        size += vault.records[stem].row[1]
        if size > library.MAX_BYTES:
            raise ValueError("comparison budget exceeded")
        if stop.is_set():
            raise InterruptedError("shadow read paused")
        path = catalog.locate(stem)
        stat = library._check_file(path)
        if (stat.st_size, stat.st_mtime_ns) != (source.size, source.modified_ns):
            raise ValueError("hot version changed")
        raw = vault.read(stem)
        if (len(raw) != source.size or hashlib.sha256(raw).hexdigest() != source.digest
                or raw != path.read_bytes()
                or library._stamp(stat) != library._stamp(library._check_file(path))):
            raise ValueError("shadow mismatch")
        rows.append([stem, source.digest])
    if stop.is_set():
        raise InterruptedError("shadow read paused")
    from .offline import _set_digest
    return _set_digest([vault.revision, rows])
