"""Crash-recoverable file and FTS transitions. Callers hold the retention lock."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .. import paths
from ..store import fts


def locate(stem):
    if not stem or Path(stem).name != stem or "\\" in stem or "\x00" in stem or len(stem.encode()) > 245:
        raise ValueError("invalid capture id")
    buf = paths.capture_buffer_dir()
    path = buf / (stem + ".json")
    if buf.is_symlink() or path.is_symlink() or path.exists() and (
            not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("unsafe capture file")
    return path


def _hidden(path):
    return path.parent / (".retiring-" + hashlib.sha256(path.name.encode()).hexdigest())


def publish_new(source, destination):
    """Publish without overwriting, or leaving two names after a macOS crash."""
    import sys
    if sys.platform == "darwin":
        import ctypes
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(os.fsencode(source), os.fsencode(destination), 4):  # RENAME_EXCL
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    elif os.name == "nt":
        os.rename(source, destination)  # Win32 refuses existing destinations
    else:
        os.link(source, destination)
        os.unlink(source)


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(conn):
    """Finish committed removals, otherwise restore the original name."""
    conn.execute("""CREATE TABLE IF NOT EXISTS capture_retirements(
                  id TEXT PRIMARY KEY, committed INTEGER NOT NULL)""")
    for stem, committed in conn.execute("SELECT id, committed FROM capture_retirements").fetchall():
        source = locate(stem)
        hidden = _hidden(source)
        if hidden.is_symlink() or (source.exists() and hidden.exists()):
            raise ValueError("ambiguous capture retirement")
        if committed:
            if source.exists() or conn.execute("SELECT 1 FROM captures WHERE id=?", (stem,)).fetchone():
                raise ValueError("retired capture changed")
            hidden.unlink(missing_ok=True)
        elif hidden.exists():
            os.rename(hidden, source)
        elif not source.is_file():
            raise ValueError("missing retirement evidence")
        _sync(source.parent)
        conn.execute("DELETE FROM capture_retirements WHERE id=?", (stem,))


def retire(conn, path):
    """Never infer deletion just because an index row lacks a source file."""
    from . import library
    if library.active():
        raise ValueError("protected local archive")
    if conn.in_transaction or locate(path.stem) != path or _hidden(path).exists() or _hidden(path).is_symlink():
        raise ValueError("unsafe capture retirement")
    conn.execute("INSERT INTO capture_retirements VALUES(?,0)", (path.stem,))
    try:
        os.rename(path, _hidden(path))
        _sync(path.parent)
        conn.execute("BEGIN IMMEDIATE")
        fts.delete_capture(conn, path.stem)
        conn.execute("DELETE FROM capture_versions WHERE id=?", (path.stem,))
        conn.execute("UPDATE capture_retirements SET committed=1 WHERE id=?", (path.stem,))
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()
        recover(conn)


def fields(data):
    meta = data.get("window_meta") or {}
    focused = data.get("focused_element") or {}
    return dict(timestamp=data["timestamp"], app_name=meta.get("app_name") or "",
                bundle_id=meta.get("bundle_id") or "", window_title=meta.get("title") or "",
                focused_role=focused.get("role") or "", focused_value=focused.get("value") or "",
                visible_text=data.get("visible_text") or "", url=data.get("url") or "")


def read(path):
    """Reject malformed JSON and timestamp/filename conflicts."""
    from ..timeline.aggregator import _stem_to_dt
    from datetime import datetime

    if locate(path.stem) != path:
        raise ValueError("capture outside buffer")
    from . import library
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = library.original(path.stem)
    else:
        if library.active():
            row = library.record(path.stem)
            if row is not None and hashlib.sha256(raw).hexdigest() != row[0]:
                raise ValueError("conflicting original")
            if library.prefers_volume(path.stem):
                raw = library.original(path.stem)
    from . import wire
    data = wire.decode(raw)
    expected = _stem_to_dt(path.stem)
    actual = datetime.fromisoformat(data["timestamp"])
    if expected is not None and actual != expected:
        raise ValueError("timestamp mismatch")
    if not all(isinstance(x, str) for x in fields(data).values()):
        raise ValueError("invalid capture metadata")
    return data


def backfill(conn, path):
    """Preserve prior observations on conflicting same-time edits; never reassign IDs."""
    attrs = fields(read(path))
    conn.execute("BEGIN IMMEDIATE")
    try:
        old = conn.execute("SELECT * FROM captures WHERE id=?", (path.stem,)).fetchone()
        if old is not None:
            if old["timestamp"] != attrs["timestamp"]:
                raise ValueError("conflicting indexed timestamp")
            if all((old[k] or "") == v for k, v in attrs.items()):
                conn.commit()
                return
            conn.execute("INSERT OR IGNORE INTO capture_versions VALUES(?,?)",
                         (path.stem, json.dumps(dict(old), sort_keys=True)))
        fts.insert_capture(conn, id=path.stem, **attrs)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def inventory(root):
    """Count and retain the precise set of missing originals without editing FTS."""
    import sqlite3
    from contextlib import closing
    from ..queue_guard import cold_root

    root = cold_root(root, "index.db")
    if root != paths.root() or not paths.capture_buffer_dir().is_dir() or paths.capture_buffer_dir().is_symlink():
        raise ValueError("unbound offline root")
    with closing(sqlite3.connect((root / "index.db").as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS capture_gaps(
                     id TEXT PRIMARY KEY, evidence_digest TEXT NOT NULL)""")
        from . import library
        ids = {p.stem for p in paths.capture_buffer_dir().glob("*.json") if locate(p.stem).is_file()}
        ids.update(library.directory())
        indexed = {r[0] for r in conn.execute("SELECT id FROM captures")}
        for key in sorted(indexed - ids):
            row = conn.execute("""SELECT id,timestamp,app_name,bundle_id,window_title,focused_role,
                                 focused_value,visible_text,url FROM captures WHERE id=?""", (key,)).fetchone()
            digest = hashlib.sha256(json.dumps(row).encode()).hexdigest()
            conn.execute("INSERT OR IGNORE INTO capture_gaps VALUES(?,?)", (key, digest))
            if conn.execute("SELECT evidence_digest FROM capture_gaps WHERE id=?", (key,)).fetchone()[0] != digest:
                raise ValueError("index-only evidence changed")
        return dict(indexed=len(indexed), files=len(ids), index_only=len(indexed - ids), unindexed=len(ids - indexed))
