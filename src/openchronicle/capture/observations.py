"""Explicit, metadata-only accounting for a sealed copy. Never estimates reclaim."""
from __future__ import annotations

import ctypes
import os
import struct
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..queue_guard import cold_root

DAY = 86400
GIB = 1 << 30


def _apfs_reader():
    if sys.platform != "darwin":
        return lambda _: None
    # sys/attr.h: RETURNED_ATTRS, CMNEXT_PRIVATESIZE, FSOPT_ATTR_CMN_EXTENDED.
    call = ctypes.CDLL(None).getattrlist
    call.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_size_t, ctypes.c_ulong]
    request = struct.pack("=HH5I", 5, 0, 0x80000000, 0, 0, 0, 8)

    def measure(file):
        buf = ctypes.create_string_buffer(32)
        if call(os.fsencode(file), request, buf, len(buf), 0x21):
            return None
        length, _, _, _, _, extended, private = struct.unpack("=6IQ", buf.raw)
        return private if length == len(buf) and extended == 8 else None

    return measure


@dataclass(frozen=True)
class Item:
    size: int
    modified: int
    private: int | None


def sample(root: Path, stop) -> dict[str, Item]:
    """The returned identities belong in the protected checkpoint, never in logs."""
    folder = cold_root(root) / "capture-buffer"
    if folder.resolve() != folder or os.path.lexists(root / ".pid"):
        raise ValueError("offline inventory required")
    measure = _apfs_reader()
    rows = {}
    with os.scandir(folder) as files:
        for i, file in enumerate(files):
            if i % 128 == 0 and stop.is_set():
                raise InterruptedError("incomplete inventory")
            if not file.name.endswith(".json"):
                continue
            info = file.stat(follow_symlinks=False)
            if (not file.is_file(follow_symlinks=False) or info.st_nlink != 1
                    or getattr(info, "st_flags", 0) & 0x40000000):
                raise ValueError("unresolved source")
            private = measure(file.path)
            if os.lstat(file.path) != info:
                raise ValueError("changed during inventory")
            rows[file.name[:-5]] = Item(info.st_size, info.st_mtime_ns, private)
    return rows


def _private(items):
    return sum(v.private for v in items) if all(v.private is not None for v in items) else None


def changes(before, after, *, indexed, archived):
    """Daily additions by UTC mtime. A changed id needs a separate byte check."""
    added = after.keys() - before.keys()
    revised = sum((after[k].size, after[k].modified) != (before[k].size, before[k].modified)
                  for k in after.keys() & before.keys())
    days = Counter()
    for k in added:
        item = after[k]
        days[datetime.fromtimestamp(item.modified / 1e9, timezone.utc).date().isoformat()] += item.size
    prev, now = _private(before.values()), _private(after.values())
    return dict(files=len(after), added=len(added), daily_added_bytes=dict(sorted(days.items())),
                removed=len(before.keys() - after.keys()), changed_metadata=revised,
                logical=sum(v.size for v in after.values()), private=now,
                private_delta=None if prev is None or now is None else now - prev,
                archive_only=None if archived is None else len(archived - after.keys()),
                unmapped=None if archived is None else len(indexed - after.keys() - archived))


def headroom(*, free, staging, daily_high, other):
    """Project without credit for hypothetical evictions or shared blocks."""
    if any(type(n) is not int or n < 0 for n in (free, staging, daily_high, other)):
        raise ValueError("missing capacity evidence")
    remaining = free - staging - other
    return dict(required=100 * GIB + 7 * daily_high + other + staging,
                pause=remaining < 100 * GIB + 7 * daily_high,
                warning=remaining < 100 * GIB + 14 * daily_high,
                projected={d: remaining - d * daily_high for d in (1, 3, 7, 14, 30, 60, 90)})
