"""Explicit offline jobs. No daemon, model, queue, or retention policy changes."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .. import paths
from ..queue_guard import cold_root
from ..session.store import processing_lock
from . import catalog, library, retention, transfer

_INTERVAL = 0.2


def _bound(root):
    if (paths.root() != root or (root / ".pid").exists()
            or paths.capture_buffer_dir().is_symlink()):
        raise ValueError("use an independent cold copy")
    return cold_root(root, "index.db")


def batches(items):
    """Enforce both limits. The input inventory is stable and independent of the job."""
    part = []
    used = 0
    for item, size in items:
        if not 0 < size <= library.MAX_BYTES:
            raise ValueError("unsupported batch member")
        if len(part) >= library.MAX_ITEMS or used + size > library.MAX_BYTES:
            yield part
            part = []
            used = 0
        part.append(item)
        used += size
    if part:
        yield part


def schedule(root, manifest, stop):
    """Interrupted mirrors can be rerun against the same checked manifest."""
    _bound(root)
    entries = ((key, library._check_file(catalog.locate(key)).st_size) for key in sorted(manifest))
    added = checked = 0
    runtime = paths.runtime_dir()
    if runtime.is_symlink():
        raise ValueError("unsafe runtime directory")
    runtime.mkdir(exist_ok=True, mode=0o700)
    for keys in batches(entries):
        if (stop.wait(_INTERVAL) or shutil.disk_usage(root).free < 100 * 1024**3
                or (hasattr(os, "getloadavg") and os.getloadavg()[0] > (os.cpu_count() or 1))):
            break
        added += library.mirror_batch(root, {k: manifest[k] for k in keys})
        checked += len(keys)
        report = dict(checked=checked, requested=len(manifest), remaining=len(manifest)-checked,
                      verified_at=int(time.time()))
        retention.atomic(runtime / "archive-verification.json", json.dumps(report).encode())
    return dict(added=added, checked=checked, remaining=len(manifest)-checked)


def _binding(root):
    # Bind checkpoint metadata and queue generation, including later drained enqueues.
    names = ("private/content-privacy/pending.sqlite3", ".retention-guard.json", "index.db")
    cold_root(root, *names)
    if not retention.status().get("blocked"):
        raise ValueError("missing retention guard")
    pending = root / names[0]
    with closing(sqlite3.connect(pending.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
            raise ValueError("pending work on checkpoint")
        generation = db.execute("SELECT value FROM state WHERE key='generation'").fetchone()
        if not generation or generation[0] < 0 or int(generation[0]) != generation[0]:
            raise ValueError("unknown privacy generation")
    return generation, tuple(library._stamp(library._check_file(root / n)) for n in names)


def rehearse(root: Path, approved, *, undo=False):
    """Park redundant hot files in a protected sibling within a sealed offline copy.

    Never unlink originals. A crash leaves a complete archive and either spelling
    of the hot file. The same digest allow-list supports resume or reversal.
    """
    _bound(root)
    if library.reader() is not None:
        raise ValueError("logical handoff only for encrypted volumes")
    if not 0 < len(approved) <= library.MAX_ITEMS:
        raise ValueError("invalid handoff batch")
    parked = root / ".parked-originals"
    parked.mkdir(exist_ok=True, mode=0o700)
    if parked.is_symlink() or parked.stat().st_mode & 0o077:
        raise ValueError("unsafe parking folder")
    changed = 0
    with processing_lock("capture retention"):
        baseline = _binding(root)
        plan = []
        used = 0
        for stem, expected in approved.items():
            hot = catalog.locate(stem)
            source, dest = hot, parked / hot.name
            if undo:
                source, dest = dest, source
            if os.path.lexists(source) == os.path.lexists(dest):
                raise ValueError("ambiguous local copies")
            current = source if os.path.lexists(source) else dest
            info = library._check_file(current)
            used += info.st_size
            if used > library.MAX_BYTES:
                raise ValueError("oversize handoff")
            raw = current.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError("changed source")
            if not undo and library.original(stem) != raw:
                raise ValueError("unverified archive")
            if current == source:
                plan.append((source, dest, library._stamp(info)))
        if _binding(root) != baseline:
            raise ValueError("checkpoint changed")
        try:
            for source, dest, stamp in plan:
                if os.path.lexists(dest) or library._stamp(library._check_file(source)) != stamp:
                    raise ValueError("changed handoff plan")
                catalog.publish_new(source, dest)
                changed += 1
                catalog._sync(dest.parent)
                catalog._sync(source.parent)
            if _binding(root) != baseline:
                raise ValueError("checkpoint changed during handoff")
        except BaseException:
            for source, dest, _ in reversed(plan[:changed]):
                if not os.path.lexists(source):
                    catalog.publish_new(dest, source)
                    catalog._sync(source.parent)
                    catalog._sync(dest.parent)
            raise
    return changed


def _set_digest(records):
    return hashlib.sha256(json.dumps(records, separators=(",", ":")).encode()).hexdigest()


def export_set(root, medium, key):
    """Finish an authenticated volume set only after every member has been sealed."""
    _bound(root)
    transfer._check_volume(medium)
    if medium.is_relative_to(root):
        raise ValueError("use a separate destination")
    medium.mkdir(mode=0o700)
    rows = []
    for stem in sorted(library.directory()):
        digest, size, _, _ = library.record(stem)
        rows.append(([stem, digest], size))
    if not rows:
        raise ValueError("empty archive")
    volume_list = []
    for i, part in enumerate(batches(rows)):
        h = transfer.export_volume(root, [r[0] for r in part], medium / f"{i:06d}.ocv", key)
        volume_list.append([h, _set_digest(part), len(part)])
    index = transfer._seal(transfer._key(key), json.dumps(volume_list).encode(), b"volume-index")
    library._publish(medium / "volumes.oc", index)
    return hashlib.sha256(index).hexdigest()


def restore_set(medium, destination, key, expected, *, legacy=False):
    """Restore into a fresh private directory. Only a complete set becomes visible."""
    import tempfile
    from . import wire

    transfer._check_volume(destination)
    if os.path.lexists(destination) or destination.is_relative_to(medium):
        raise ValueError("use an independent new destination")
    manifest = medium / "volumes.oc"
    transfer._check_volume(manifest)
    if library._check_file(manifest).st_size > 16 * 1024**2:
        raise ValueError("oversized volume index")
    index = manifest.read_bytes()
    if hashlib.sha256(index).hexdigest() != expected:
        raise ValueError("unexpected volume set")
    volumes = json.loads(transfer._open(transfer._key(key), index, b"volume-index"))
    if not volumes:
        raise ValueError("empty volume set")
    total = 0
    with tempfile.TemporaryDirectory(prefix=".unpack-", dir=destination.parent) as tmp:
        base = Path(tmp)
        out = base / "capture-buffer"
        out.mkdir(mode=0o700)
        for i, (digest, checksum, count) in enumerate(volumes):
            part = base / str(i)
            got = transfer.restore_volume(medium / f"{i:06d}.ocv", digest, part, key)
            records = []
            for file in sorted((part / "capture-buffer").iterdir(), key=lambda f: f.stem):
                raw = file.read_bytes()
                records.append([file.stem, hashlib.sha256(raw).hexdigest()])
                if legacy and (expanded := wire.legacy(raw)) != raw:
                    if shutil.disk_usage(base).free < library.RESERVE + len(expanded):
                        raise ValueError("insufficient recovery space")
                    library._publish(out / file.name, expanded, file.stat().st_mtime_ns)
                else:
                    catalog.publish_new(file, out / file.name)
            if got != count or _set_digest(records) != checksum:
                raise ValueError("wrong restored volume")
            total += count
        catalog._sync(out)
        destination.mkdir(mode=0o700)
        out.rename(destination / "capture-buffer")
        catalog._sync(destination)
        catalog._sync(destination.parent)
    return total
