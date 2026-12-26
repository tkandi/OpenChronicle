"""Logical, bounded read-path handoff on sealed copies. Nothing is moved."""
from __future__ import annotations

import os
import shutil
from contextlib import contextmanager
from threading import Event

from .. import paths
from ..session.store import processing_lock
from ..timeline.aggregator import _stem_to_dt
from . import (catalog, hot_window, library, observations, offline, pilot_evidence,
               retention, rollout_review, volume_index)

_LEGACY = b"originals\n"


def _slot(root):
    if paths.runtime_dir().is_symlink() or library.active():
        raise ValueError("expected an independent idle copy")
    return volume_index._folder(root) / "pilot"


def _read(slot):
    return volume_index._read(slot) if os.path.lexists(slot) else _LEGACY


def _ticket(root, vault, approved, queue_digest, now):
    if not 0 < len(approved) <= hot_window.PILOT_COUNT:
        raise ValueError("invalid pilot cohort")
    folder = volume_index._folder(root)
    if volume_index._read(folder / vault.revision) != vault.descriptor():
        raise library.Unavailable("volume revision changed")
    state = pilot_evidence.checkpoint(root, approved, queue_digest=queue_digest, now=now)
    if state["reasons"]:
        raise ValueError("protected checkpoint")
    total = 0
    rows = []
    for k, digest in sorted(approved.items()):
        p = catalog.locate(k)
        info = library._check_file(p)
        dt = _stem_to_dt(k)
        item = vault.records[k]
        cutoff = now - hot_window.PILOT_AGE
        total += info.st_size
        if (total > hot_window.PILOT_BYTES or dt is None or dt.utcoffset() is None
                or not 0 < dt.timestamp() < cutoff
                or not all(0 < v < cutoff * 10**9 for v in (info.st_mtime_ns, item.row[3]))
                or (digest, info.st_size) != item.row[:2]):
            raise ValueError("unverified or recent candidate")
        rows.append([k, digest, library._stamp(info)])
    return offline._set_digest([1, vault.revision, state["token"], rows]).encode()


def baseline(root, vault, approved, *, queue_digest, now):
    """Pin the reviewed source versions and guards before observation starts."""
    _slot(root)
    with processing_lock("capture retention"):
        return _ticket(root, vault, dict(approved), queue_digest, now).decode()


def activate(root, vault, approved, *, queue_digest, trace, checkpoint, now, daily_high, staging, other,
             busy, stop: Event):
    """Commit a selector only. Always retain every hot byte for immediate rollback."""
    slot = _slot(root)
    approved = dict(approved)

    def resources():
        free = shutil.disk_usage(root).free
        if (stop.is_set() or busy() or observations.headroom(free=free, staging=staging,
                                                            daily_high=daily_high, other=other)["pause"]):
            raise InterruptedError("pilot deferred")

    def ticket():
        resources()
        proof = _ticket(root, vault, approved, queue_digest, now)
        if proof.decode() != checkpoint:
            raise ValueError("selection differs from shadow baseline")
        return proof

    if (not isinstance(trace, rollout_review.Review) or not trace.shadow or trace.reasons
            or trace.elapsed < 3 * observations.DAY or not 0 <= now - trace.through < rollout_review.WINDOW
            or not vault.exhaustive):
        raise ValueError("missing full verification or shadow window")
    with processing_lock("capture retention"):
        proof = ticket()
        before = _read(slot)
        if before not in (_LEGACY, proof):
            raise ValueError("withdraw previous selection first")
        items = {k: hot_window.Original(h, vault.records[k].row[1], catalog.locate(k).stat().st_mtime_ns)
                 for k, h in approved.items()}
        hot_window.compare(vault, items, approved, stop)
        vault.check()
        if ticket() != proof or _read(slot) != before:
            raise ValueError("pilot inputs changed")
        if before != proof:
            retention.atomic(slot, proof)
        try:
            if _read(slot) != proof or ticket() != proof:
                raise ValueError("stale selector")
        except BaseException:
            if _read(slot) == proof:
                retention.atomic(slot, _LEGACY)
            raise
        return proof.decode(), int(before != proof)


@contextmanager
def selected(root, vault, approved, *, queue_digest, now, receipt):
    """Revalidate on every opening; expired contexts cannot leak the selector."""
    slot = _slot(root)
    approved = dict(approved)
    with processing_lock("capture retention"):
        proof = _ticket(root, vault, approved, queue_digest, now)
        if _read(slot) != proof or receipt != proof.decode():
            raise ValueError("unapproved selector")
        with library.volume_view(root, vault):
            token = library._PREFERRED.set(frozenset(approved))
            try:
                yield
            finally:
                library._PREFERRED.reset(token)


def withdraw(root, receipt):
    """No key, volume, database restore or request submission is required."""
    slot = _slot(root)
    with processing_lock("capture retention"):
        value = _read(slot)
        if value == _LEGACY:
            return False
        if value != receipt.encode():
            raise ValueError("different selector")
        retention.atomic(slot, _LEGACY)
        return True
