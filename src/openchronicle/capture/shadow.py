"""Resumable offline comparisons. Checkpoints measure progress, never consent."""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import asdict

from .. import paths
from ..session.store import processing_lock
from . import catalog, hot_window, library, observations, offline, retention


def _stamp(root, vault, originals, keys):
    rows = []
    for k in keys:
        p = catalog.locate(k)
        rows.append([k, asdict(originals[k]), library._stamp(library._check_file(p))])
    return offline._set_digest([1, vault.revision, library._stamp((root / "index.db").stat()), rows])


def _progress(path, token, total):
    if not os.path.lexists(path):
        return 0
    if library._check_file(path).st_size > 2048:
        raise ValueError("invalid comparison cursor")
    data = json.loads(path.read_bytes())
    offset = data["checked"]
    if (type(offset) is not int or not 0 <= offset <= total
            or data["token"] != token or data["requested"] != total):
        raise ValueError("stale comparison cursor")
    return offset


def run(root, vault, originals, keys, stop, *, daily_high, staging, other, busy,
        max_batches=None):
    """Run on one worker. Repeated calls resume only the same sealed snapshot."""
    offline._bound(root)
    ordered = sorted(keys)
    if not ordered or len(set(ordered)) != len(ordered) or not set(ordered) <= vault.records.keys():
        raise ValueError("invalid shadow cohort")
    if max_batches is not None and (type(max_batches) is not int or max_batches <= 0):
        raise ValueError("invalid batch limit")
    if paths.runtime_dir().is_symlink():
        raise ValueError("unsafe comparison state")
    with processing_lock("offline volume audit"):
        vault.check()
        token = _stamp(root, vault, originals, ordered)
        file = paths.runtime_dir() / ("shadow-" + token + ".json")
        total = len(ordered)
        at = start = _progress(file, token, total)
        batches = 0
        sizes = ((k, vault.records[k].row[1]) for k in ordered[start:])
        state = "done"
        for group in offline.batches(sizes):
            if max_batches is not None and batches >= max_batches:
                state = "yield"
                break
            if stop.wait(offline._INTERVAL):
                state = "interrupted"
                break
            if busy() or (hasattr(os, "getloadavg") and os.getloadavg()[0] > (os.cpu_count() or 1)):
                state = "busy"
                break
            if observations.headroom(free=shutil.disk_usage(root).free, staging=staging,
                                     daily_high=daily_high, other=other)["pause"]:
                state = "space"
                break
            try:
                proof = hot_window.compare(vault, originals, group, stop)
            except InterruptedError:
                state = "interrupted"
                break
            at += len(group)
            batches += 1
            report = dict(token=token, checked=at, requested=total,
                          last_batch=proof, verified_at=int(time.time()))
            retention.atomic(file, json.dumps(report).encode())
        vault.check()
        if _stamp(root, vault, originals, ordered) != token:
            raise ValueError("snapshot changed during comparison")
        return dict(state=state, token=token, checked=at, requested=total, remaining=total-at,
                    newly_checked=at-start, batches=batches)
