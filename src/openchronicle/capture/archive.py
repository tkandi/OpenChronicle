"""Cold-copy retention review. No automatic unpinning or archive expiry."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime

from .. import paths, privacy_pending
from ..queue_guard import cold_root
from ..session.store import processing_lock
from ..timeline.aggregator import _stem_to_dt
from . import catalog, retention


def _private(folder):
    if (folder.resolve() != folder or not folder.is_dir() or folder.stat().st_uid != os.getuid()
            or folder.stat().st_mode & 0o077):
        raise ValueError("expected private non-symlink directory")


def _bound(root):
    from . import library
    if library.active():
        raise ValueError("restore full legacy layout before retention review")
    root = cold_root(root, "index.db", "private/content-privacy/pending.sqlite3")
    if paths.root() != root or not paths.capture_buffer_dir().is_dir() or paths.capture_buffer_dir().is_symlink():
        raise ValueError("expected an isolated capture root")
    archive = root / ".review-archive"
    archive.mkdir(exist_ok=True, mode=0o700)
    _private(archive)
    return archive


def _state(root):
    q = privacy_pending.saved_stats()
    if not retention.valid_queue(q) or "generation" not in q:
        raise ValueError("unknown privacy state")
    with closing(sqlite3.connect((root / "index.db").as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        row = db.execute("SELECT scan_end FROM timeline_progress WHERE singleton=1").fetchone()
        if not row:
            raise ValueError("unknown scan progress")
        progress = datetime.fromisoformat(row[0])
        if progress.tzinfo is None or progress.timestamp() > time.time() + 60:
            raise ValueError("invalid scan progress")
        return dict(scan=progress.timestamp(),
                    **{k: q[k] for k in ("generation", "count", "oldest", "recovery_floor", "expired", "evicted")})


def _digest(path):
    if path.is_symlink() or path.stat().st_nlink != 1 or not path.is_file():
        raise ValueError("unsafe archive file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seal(root, *, hours, image_hours, max_mb):
    """Verify a pre-cloned archive or make a private copy. Never move a source."""
    if not all(type(n) is int and n >= 0 for n in (hours, image_hours, max_mb)) or not hours:
        raise ValueError("invalid retention policy")
    archive = _bound(root)
    folder = archive / "files"
    folder.mkdir(exist_ok=True, mode=0o700)
    _private(folder)
    manifest = archive / "manifest"
    if manifest.exists() or manifest.is_symlink():
        raise ValueError("existing sealed archive")
    state = _state(root)
    items = {}
    now = time.time()
    for p in sorted(paths.capture_buffer_dir().glob("*.json")):
        if catalog.locate(p.stem) != p:
            raise ValueError("invalid capture path")
        dest = folder / p.name
        before = p.stat()
        digest = _copy(p, dest)
        if retention.signature(p.stat()) != retention.signature(before):
            raise ValueError("archive mismatch")
        stamp = _stem_to_dt(p.stem)
        if stamp is None:
            raise ValueError("unrecognized capture timestamp")
        items[p.name] = [digest, before.st_size, before.st_mtime_ns, stamp.timestamp()]
    if set(items) != {p.name for p in folder.iterdir() if p.name != ".review-staging"} or state != _state(root):
        raise ValueError("archive changed while sealing")
    databases = {name: _copy(root / name, archive / name.split("/")[-1]) for name in (PENDING, CATALOG)}
    if state != _state(root):
        raise ValueError("archive state changed")
    from .generation import boundary
    data = dict(version=2, databases=databases, predecessor=boundary(root), state=state, at=now,
                hours=hours, image_hours=image_hours,
                max_mb=max_mb, items=items)
    raw = json.dumps(data, sort_keys=True, allow_nan=False).encode()
    catalog._sync(folder)
    retention.atomic(manifest, raw)
    return hashlib.sha256(raw).hexdigest()


def verified(root, expected):
    archive = _bound(root)
    _private(archive / "files")
    path = archive / "manifest"
    if _digest(path) != expected:
        raise ValueError("manifest mismatch")
    doc = json.loads(path.read_bytes())
    actual = _state(root)
    state = doc["state"]
    if state["recovery_floor"] is not None and actual["recovery_floor"] is None:
        with closing(sqlite3.connect((root / PENDING).as_uri() + "?mode=ro&immutable=1", uri=True)) as vault:
            if vault.execute("SELECT 1 FROM sqlite_master WHERE name='reviewed_floors'").fetchone():
                proof = vault.execute("SELECT generation,floor,scan FROM reviewed_floors WHERE manifest=?",
                                      (expected,)).fetchone()
                if proof == (state["generation"], state["recovery_floor"], state["scan"]):
                    actual["recovery_floor"] = state["recovery_floor"]
    if doc["version"] != 2 or state != actual:
        raise ValueError("progress or privacy state changed")
    return doc


def review_batch(root, expected):
    """Only for a reviewed copy. Re-run for each batch and a final empty plan.

    Recheck the original policy, queue generation, safe progress, source and
    archive bytes. A hold is retained after every nonempty batch. The
    privacy floor is never changed here, even when pending count is zero.
    """
    from .scheduler import _apply_retention

    with processing_lock("capture retention"):
        doc = verified(root, expected)
        from .generation import check
        check(root, expected, doc)
        queue = privacy_pending.stats()
        if (not retention.valid_queue(queue) or queue["count"] or queue["recovery_floor"] is not None
                or any(doc["state"][key] != queue[key] for key in doc["state"] if key not in ("scan", "recovery_floor"))):
            raise ValueError("privacy barrier requires independent recovery")
        now = doc["at"]
        image = doc["image_hours"]
        buf = paths.capture_buffer_dir()
        ledger = root / ".review-archive" / "approved"
        if ledger.is_symlink():
            raise ValueError("unsafe review ledger")
        prior = json.loads(ledger.read_bytes()) if ledger.exists() else {}
        _verify_all(root, doc, prior)
        actions = retention.plan(buf, doc["state"]["scan"], queue, now - doc["hours"] * 3600,
                                 now - image * 3600 if 0 < image < doc["hours"] else None,
                                 doc["max_mb"] * 1024 * 1024, reviewed=True)
        if actions:
            prior.update({action.path.name: action.kind for action in actions})
            retention.atomic(ledger, json.dumps(prior, sort_keys=True).encode())
        counts = dict(deleted=0, stripped=0, evicted=0)
        if doc.get("predecessor"):
            check(root, expected, doc)
            retention.block("separate_generation")
        _apply_retention(actions, queue, counts)
        return counts


def _verify_all(root, doc, prior):
    buf = root / "capture-buffer"
    if any(p.name not in doc["items"] for p in buf.glob("*.json")):
        raise ValueError("unarchived capture")
    # Validate the whole source set before planning. A changed mtime could
    # otherwise exclude a damaged file from verification and release a hold.
    for name, (digest, size, mtime, _) in doc["items"].items():
        source = buf / name
        saved = root / ".review-archive" / "files" / name
        if _digest(saved) != digest:
            raise ValueError("review archive changed")
        if not source.exists() and not source.is_symlink() and prior.get(name) in ("deleted", "evicted"):
            continue
        actual = _digest(source)
        if source.stat().st_mtime_ns != mtime:
            raise ValueError("capture age changed")
        if actual != digest:
            stripped = retention.stripped(saved) if prior.get(name) == "stripped" else None
            if not stripped or hashlib.sha256(stripped).hexdigest() != actual:
                raise ValueError("review source changed")


PENDING = "private/content-privacy/pending.sqlite3"
CATALOG = "index.db"


def _copy(source, dest):
    """Resume complete bytes after interruption. Never overwrite an archive entry."""
    import tempfile
    if not dest.exists():
        staging = dest.parent / ".review-staging"
        staging.mkdir(mode=0o700, exist_ok=True)
        _private(staging)
        fd, tmp = tempfile.mkstemp(dir=staging)
        try:
            with os.fdopen(fd, "wb") as target, source.open("rb") as stream:
                shutil.copyfileobj(stream, target)
                target.flush()
                os.fsync(target.fileno())
            if dest.exists() or dest.is_symlink():
                raise ValueError("unexpected archive entry")
            os.replace(tmp, dest)
            catalog._sync(dest.parent)
        finally:
            from pathlib import Path
            Path(tmp).unlink(missing_ok=True)
    digest = _digest(dest)
    if _digest(source) != digest:
        raise ValueError("archive copy mismatch")
    return digest


def _disabled(root):
    import tomllib
    cold_root(root, "config.toml")
    cfg = tomllib.loads((root / "config.toml").read_text())
    if cfg.get("capture", {}).get("content_privacy_enabled") is not False:
        raise ValueError("offline review requires explicit disabled inspection")


def coverage(root, expected, *, generation_start=None):
    """Conservative evidence for a disabled, empty queue with a stranded floor.

    Do not infer idle time from absent captures. Every instant up to the sealed
    scan boundary needs a continuous non-overlapping block, the matching number
    of captures, and a durable index. Historical loss is never silently waived.
    """
    from bisect import bisect_left
    doc = verified(root, expected)
    _disabled(root)
    state = doc["state"]
    start, end = state["recovery_floor"], state["scan"]
    if generation_start is not None:
        if start is not None or not doc.get("predecessor") or doc["predecessor"]["start"] != generation_start:
            raise ValueError("invalid generation coverage")
        start = generation_start
    if start is None or start >= end:
        raise ValueError("no stranded recovery interval")
    reasons = set()
    if state["count"] or state["expired"] or state["evicted"] or state["oldest"] is not None:
        reasons.add("pending_or_loss")
    folder = root / ".review-archive"
    for name in (PENDING, CATALOG):
        active = name != CATALOG or generation_start is None
        if (active and _digest(root / name) != doc["databases"][name] or
                _digest(folder / (name.split("/")[-1])) != doc["databases"][name]):
            raise ValueError("database version changed")
    with closing(sqlite3.connect((root / PENDING).as_uri() + "?mode=ro&immutable=1", uri=True)) as vault:
        if (vault.execute("SELECT 1 FROM losses LIMIT 1").fetchone()
                or vault.execute("SELECT 1 FROM state WHERE key LIKE 'legacy_gap_%'").fetchone()
                or vault.execute("SELECT 1 FROM enqueues WHERE generation>?", (state["generation"],)).fetchone()):
            reasons.add("loss_or_untracked_enqueue")
    times = sorted(v[3] for v in doc["items"].values() if start <= v[3] < end)
    gaps = []
    cursor = start
    blocks = 0
    source = root if generation_start is None else folder
    with closing(sqlite3.connect((source / CATALOG).as_uri() + "?mode=ro&immutable=1", uri=True)) as index:
        if (index.execute("SELECT 1 FROM classifier_pending_writes LIMIT 1").fetchone()
                or index.execute("""SELECT 1 FROM sessions WHERE unixepoch(start_time)<?
                 AND (end_time IS NULL OR unixepoch(end_time)>=?) AND (status!='reduced'
                 OR classified_end IS NULL OR unixepoch(classified_end)<unixepoch(end_time)) LIMIT 1""",
                                 (end, start)).fetchone()):
            reasons.add("unfinished_work")
        identifiers = set()
        for key, stamp in index.execute("SELECT id,timestamp FROM captures"):
            dt = datetime.fromisoformat(stamp)
            if dt.tzinfo is None:
                reasons.add("invalid_capture_time")
            if start <= dt.timestamp() < end:
                name = key + ".json"
                identifiers.add(name)
                if name not in doc["items"] or dt.timestamp() != doc["items"][name][3]:
                    reasons.add("index_gap")
        if identifiers != {name for name, v in doc["items"].items() if start <= v[3] < end}:
            reasons.add("unindexed_capture")
        for lo, hi, count, entries in index.execute("""SELECT start_time,end_time,capture_count,entries
                FROM timeline_blocks ORDER BY julianday(start_time)"""):
            a, b = datetime.fromisoformat(lo), datetime.fromisoformat(hi)
            if a.tzinfo is None or b.tzinfo is None or a >= b:
                reasons.add("invalid_block")
                continue
            x, y = a.timestamp(), b.timestamp()
            if y <= start or x >= end:
                continue
            if x > cursor:
                gaps.append((cursor, x))
            if x < cursor or y > end:
                reasons.add("overlap_or_partial")
            result = json.loads(entries)
            if (not isinstance(result, list) or count <= 0 or not result
                    or count != bisect_left(times, y) - bisect_left(times, x)):
                reasons.add("unproved_window")
            cursor = max(cursor, y)
            blocks += 1
    if cursor < end:
        gaps.append((cursor, end))
    if gaps:
        reasons.add("uncovered_time")
    return dict(eligible=not reasons, reasons=sorted(reasons), blocks=blocks, captures=len(times),
                gaps=len(gaps), gap_seconds=sum(b - a for a, b in gaps),
                intervals=gaps, generation=state["generation"], manifest=expected)


def resolve_floor(root, expected):
    """Only on a cold copy. Never route data to a detector to manufacture coverage."""
    with processing_lock("capture retention"):
        result = coverage(root, expected)
        if not result["eligible"]:
            raise ValueError("unproven recovery interval")
        doc = verified(root, expected)
        _verify_all(root, doc, {})
        retention.block("review_next_batch")
        with closing(sqlite3.connect((root / PENDING).as_uri() + "?mode=rw", uri=True)) as vault, vault:
            vault.execute("BEGIN IMMEDIATE")
            state = privacy_pending._stats(vault, None)
            if (any(state[key] != v for key, v in doc["state"].items() if key != "scan")
                    or _digest(root / CATALOG) != doc["databases"][CATALOG]):
                raise ValueError("concurrent change")
            _disabled(root)
            vault.execute("""CREATE TABLE IF NOT EXISTS reviewed_floors(
                          manifest TEXT PRIMARY KEY, generation INTEGER, floor REAL, scan REAL)""")
            vault.execute("INSERT INTO reviewed_floors VALUES(?,?,?,?)",
                          (expected, state["generation"], state["recovery_floor"], doc["state"]["scan"]))
            if vault.execute("DELETE FROM state WHERE key='recovery_floor' AND value=?",
                             (state["recovery_floor"],)).rowcount != 1:
                raise ValueError("floor changed")
        return result


def restore_fresh(root, expected, destination):
    """Restore the sealed pre-review catalog, vault and originals to a new sibling."""
    _bound(root)
    if (destination.parent != root.parent or destination.exists() or destination.is_symlink()
            or destination.resolve() != destination):
        raise ValueError("new sibling destination required")
    folder = root / ".review-archive"
    if _digest(folder / "manifest") != expected:
        raise ValueError("manifest mismatch")
    doc = json.loads((folder / "manifest").read_bytes())
    destination.mkdir(mode=0o700)
    for name in (PENDING, CATALOG):
        target = destination / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _copy(folder / target.name, target) != doc["databases"][name]:
            raise ValueError("database restore mismatch")
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("database restore integrity failure")
    dest = destination / "capture-buffer"
    dest.mkdir(mode=0o700)
    for name, (digest, _, mtime, _) in doc["items"].items():
        target = dest / name
        if target.parent != dest or _copy(folder / "files" / name, target) != digest:
            raise ValueError("capture restore mismatch")
        os.utime(target, ns=(mtime, mtime))
    if doc.get("predecessor"):
        from .generation import MARK
        retention.atomic(destination / MARK, json.dumps(doc["predecessor"]).encode())
    retention.atomic(destination / ".offline-copy", b"isolated-v1\n")
    retention.atomic(destination / ".retention-guard.json", b'{"blocked":true,"reason":"restored"}')
    return len(doc["items"])
