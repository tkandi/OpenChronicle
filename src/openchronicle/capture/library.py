"""Local archive with a small online directory. Publishing is additive, never eviction."""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from .. import paths
from ..queue_guard import cold_root
from ..session.store import processing_lock
from . import catalog, packing

MAP = "capture-map.sqlite3"
OBJECTS = "capture-archive"
MAX_ITEMS = 100
MAX_BYTES = 256 << 20
RESERVE = 64 << 30


class Unavailable(OSError):
    """The source was registered, but cannot be trusted or read now."""


def _check_file(file: Path):
    info = file.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or file.parent.is_symlink()):
        raise Unavailable("unsafe archive input")
    return info


_VIEW = ContextVar("offline_volumes", default=None)


_PREFERRED = ContextVar("offline_preferred_ids", default=frozenset())


def prefers_volume(stem):
    return stem in _PREFERRED.get() and reader() is not None


def _loose(root):
    return os.path.lexists(root / MAP) or os.path.lexists(root / OBJECTS)


def reader():
    view = _VIEW.get()
    if view is None:
        return None
    root, marker, lease = view
    if not lease or root != paths.root() or _loose(root) or os.path.lexists(root / ".pid"):
        raise Unavailable("offline volume context changed")
    try:
        if _stamp(_check_file(root / ".offline-copy")) != marker:
            raise Unavailable("stale offline context")
    except OSError:
        raise Unavailable("offline acknowledgement lost") from None
    return lease[0]


@contextmanager
def volume_view(root, vault):
    """Opt in only for this isolated task. Never auto-discover keys or archives."""
    from .volumes import Volumes

    if (root != paths.root() or _VIEW.get() is not None or not isinstance(vault, Volumes)
            or _loose(root) or os.path.lexists(root / ".pid")):
        raise ValueError("expected independent offline volume view")
    marker = _stamp(_check_file(cold_root(root) / ".offline-copy"))
    vault.check()
    lease = [vault]
    token = _VIEW.set((root, marker, lease))
    try:
        yield vault
    finally:
        lease.clear()  # also expire contexts inherited by asynchronous children
        _VIEW.reset(token)


def active():
    return _VIEW.get() is not None or _loose(paths.root())


def _db(root, *, create=False):
    if _VIEW.get() is not None:
        raise Unavailable("cannot mix archive formats")
    path = root / MAP
    if root.resolve() != root:
        raise Unavailable("unsafe archive root")
    if os.path.lexists(path):
        _check_file(path)
    elif not create:
        raise Unavailable("archive directory unavailable")
    for suffix in ("-journal", "-wal", "-shm"):
        if os.path.lexists(str(path) + suffix):
            _check_file(Path(str(path) + suffix))
    db = sqlite3.connect(path.as_uri() + ("?mode=rwc" if create else "?mode=ro"),
                         timeout=2.0, uri=True)
    try:
        if create:
            path.chmod(0o600)
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS originals(
                stem TEXT PRIMARY KEY, sha TEXT NOT NULL, size INTEGER NOT NULL,
                packed INTEGER NOT NULL, modified INTEGER NOT NULL)""")
        else:
            db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise


def directory():
    if (vault := reader()) is not None:
        return set(vault.records)
    if not active():
        return set()
    try:
        with closing(_db(paths.root())) as db:
            return {r[0] for r in db.execute("SELECT stem FROM originals")}
    except (OSError, sqlite3.Error) as exc:
        raise Unavailable("archive directory unavailable") from exc


def record(stem):
    if (vault := reader()) is not None:
        entry = vault.records.get(stem)
        return None if entry is None else entry.row
    if not active():
        return None
    try:
        with closing(_db(paths.root())) as db:
            return db.execute("SELECT sha,size,packed,modified FROM originals WHERE stem=?",
                              (stem,)).fetchone()
    except (OSError, sqlite3.Error) as exc:
        raise Unavailable("archive directory unavailable") from exc


def object_path(root, stem):
    folder = root / OBJECTS
    if folder.is_symlink() or folder.resolve() != folder:
        raise Unavailable("unsafe object directory")
    return folder / (hashlib.sha256(stem.encode()).hexdigest() + ".ocp")


def _verified(path, stem, row):
    size = _check_file(path).st_size
    if size != row[2] or size > packing.LIMIT + 40:
        raise Unavailable("archive size mismatch")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        raw = packing.unpack(stem, f.read(size + 1))
    if len(raw) != row[1] or hashlib.sha256(raw).hexdigest() != row[0]:
        raise Unavailable("archive version mismatch")
    return raw


def original(stem):
    if (vault := reader()) is not None:
        return vault.read(stem)
    row = record(stem)
    if row is None:
        raise FileNotFoundError("unknown capture")
    try:
        return _verified(object_path(paths.root(), stem), stem, row)
    except (OSError, ValueError) as exc:
        raise Unavailable("archived original unavailable") from exc


def sources():
    """Return logical legacy paths, once per id, without loading any content."""
    buf = paths.capture_buffer_dir()
    if buf.is_symlink():
        raise ValueError("unsafe capture buffer")
    names = directory()
    if buf.exists():
        with os.scandir(buf) as entries:
            for entry in entries:
                if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    names.add(entry.name[:-5])
    return [buf / (stem + ".json") for stem in names]


def _publish(path, data, modified=None):
    fd, tmp = tempfile.mkstemp(prefix=".writing-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if modified is not None:
                os.utime(stream.fileno(), ns=(modified, modified))
            os.fsync(stream.fileno())
        catalog.publish_new(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    catalog._sync(path.parent)


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _publish_original(root, file, info, expected):
    if _stamp(_check_file(file)) != _stamp(info):
        raise ValueError("capture changed during packing")
    raw = file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("capture does not match manifest")
    obj = object_path(root, file.stem)
    if not os.path.lexists(obj):
        encoded = packing.pack(file.stem, raw)
        _publish(obj, encoded)
    row = expected, len(raw), _check_file(obj).st_size, info.st_mtime_ns
    if _verified(obj, file.stem, row) != raw or _stamp(_check_file(file)) != _stamp(info):
        raise ValueError("archive publication failed")
    return row


def mirror_batch(root: Path, expected: dict[str, str]):
    """Idempotent offline copy. Neither progress nor the privacy barrier is moved."""
    if _VIEW.get() is not None:
        raise Unavailable("volume view is read-only")
    if root != paths.root() or not 0 < len(expected) <= MAX_ITEMS:
        raise ValueError("invalid archive batch")
    cold_root(root, "index.db")
    with processing_lock("capture retention"):
        batch = [(catalog.locate(stem), digest) for stem, digest in expected.items()]
        files = [(p, _check_file(p), h) for p, h in batch]
        total = sum(info.st_size for _, info, _ in files)
        if total > MAX_BYTES or shutil.disk_usage(root).free < RESERVE + 2 * total:
            raise ValueError("archive batch exceeds resource limits")
        folder = root / OBJECTS
        folder.mkdir(mode=0o700, exist_ok=True)
        if (folder.is_symlink() or folder.stat().st_mode & 0o077
                or folder.stat().st_uid != os.getuid()):
            raise ValueError("unsafe archive folder")
        with closing(_db(root, create=True)) as db:
            catalog._sync(root)
            rows = []
            for file, info, digest in files:
                prior = db.execute("SELECT sha,size,packed,modified FROM originals WHERE stem=?",
                                   (file.stem,)).fetchone()
                if prior is not None:
                    if prior[0] != digest or prior[3] != info.st_mtime_ns:
                        raise ValueError("archive identity changed")
                    if original(file.stem) != file.read_bytes():
                        raise ValueError("archive copy changed")
                    continue
                rows.append((file.stem, *_publish_original(root, file, info, digest)))
            with db:
                if any(_stamp(_check_file(p)) != _stamp(info) for p, info, _ in files):
                    raise ValueError("batch changed before commit")
                db.executemany("INSERT INTO originals VALUES(?,?,?,?,?)", rows)
            return len(rows)


def restore_batch(root: Path, destination: Path, stems):
    """Materialize checked legacy files only into a separate private offline tree."""
    if root != paths.root() or destination == root or destination.is_relative_to(root):
        raise ValueError("expected a separate recovery root")
    cold_root(root)
    cold_root(destination)
    if not 0 < len(stems) <= MAX_ITEMS:
        raise ValueError("invalid recovery batch")
    buf = destination / "capture-buffer"
    buf.mkdir(exist_ok=True, mode=0o700)
    if buf.is_symlink() or buf.resolve() != buf:
        raise ValueError("unsafe recovery directory")
    size = 0
    count = 0
    for stem in stems:
        target = buf / catalog.locate(stem).name
        row = record(stem)
        raw = original(stem)
        size += len(raw)
        if size > MAX_BYTES or shutil.disk_usage(destination).free < RESERVE + len(raw):
            raise ValueError("recovery exceeds resource limits")
        if not os.path.lexists(target):
            _publish(target, raw, row[3])
            count += 1
        _check_file(target)
        if target.read_bytes() != raw:
            raise ValueError("recovery destination conflict")
    return count
