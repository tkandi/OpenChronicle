"""Restore sealed originals into a third layout. No database or cursor rollback."""
from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import paths
from ..queue_guard import cold_root
from . import catalog, library, observations, packing


@dataclass(frozen=True)
class Result:
    restored: int
    present: int
    conflicts: int


def _private(root):
    cold_root(root)
    if os.path.lexists(root / ".pid") or (root / "capture-buffer").is_symlink():
        raise ValueError("offline layout required")


def _buffer(folder):
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.resolve() != folder or folder.stat().st_uid != os.getuid() or not folder.is_dir():
        raise ValueError("unsafe restore folder")


def _checked(path):
    st = library._check_file(path)
    if st.st_size > packing.LIMIT or getattr(st, "st_flags", 0) & 0x40000000:
        raise ValueError("restore input unavailable")
    raw = path.read_bytes()
    if library._stamp(st) != library._stamp(library._check_file(path)):
        raise ValueError("changed restore input")
    return raw, st.st_mtime_ns


def _clone(src, dst, raw):
    """Require an actual private clone. Never silently fall back to a full write."""
    if sys.platform != "darwin":
        raise ValueError("clone mode requires macOS")
    library._check_file(src)
    if src.resolve() != src or src.stat().st_dev != dst.parent.stat().st_dev:
        raise ValueError("invalid retained source")
    clone = ctypes.CDLL(None, use_errno=True).clonefile
    clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    with tempfile.TemporaryDirectory(dir=dst.parent) as work:
        staged = Path(work) / "original"
        if clone(os.fsencode(src), os.fsencode(staged), 1):
            raise OSError(ctypes.get_errno(), "retained clone failed")
        if _checked(staged)[0] != raw:
            raise ValueError("clone is not the verified original")
        with staged.open("rb") as f:
            os.fsync(f.fileno())
        catalog.publish_new(staged, dst)
        catalog._sync(dst.parent)


def restore(root, destination, approved, *, daily_high, other, retained=None):
    """Resume by digest. A conflict leaves the active spelling and increment intact.

    In clone mode a retained file can supply storage only after an independent
    volume read; it never substitutes for a failed read. No activation here.
    """
    if root != paths.root() or not 0 < len(approved) <= library.MAX_ITEMS:
        raise ValueError("invalid recovery batch")
    roots = [root, destination] + ([retained] if retained is not None else [])
    for folder in roots:
        _private(folder)
        if any(folder.is_relative_to(other_root) for other_root in roots if other_root != folder):
            raise ValueError("nested layout")
    if len(set(roots)) != len(roots):
        raise ValueError("separate layouts required")
    buf = destination / "capture-buffer"
    _buffer(buf)
    budget = restored = present = conflicts = 0
    for stem, expected in approved.items():
        src = catalog.locate(stem)
        target = buf / src.name
        row = library.record(stem)
        size = row[1] if row else library._check_file(src).st_size
        budget += size
        if (budget > library.MAX_BYTES or observations.headroom(
                free=shutil.disk_usage(destination).free, staging=2 * size,
                daily_high=daily_high, other=other)["pause"]):
            raise ValueError("recovery space or batch limit")
        if row:
            data, modified = library.original(stem), row[3]
            if os.path.lexists(src) and _checked(src)[0] != data:
                raise ValueError("hot and cold versions differ")
        else:
            data, modified = _checked(src)
        if len(data) != size or hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("unexpected version")
        if os.path.lexists(target):
            if _checked(target)[0] == data:
                present += 1
                continue
            conflicts += 1
            folder = destination / ".restore-conflicts"
            _buffer(folder)
            target = folder / packing.digest(stem, data).hex()
        if not os.path.lexists(target):
            if retained is None:
                library._publish(target, data, modified)
            else:
                _clone(retained / "capture-buffer" / src.name, target, data)
            if target.parent == buf:
                restored += 1
        if _checked(target)[0] != data:
            raise ValueError("restore verification failed")
    return Result(restored, present, conflicts)
