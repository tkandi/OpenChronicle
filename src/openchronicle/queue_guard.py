"""Additive delivery ledger. An untracked request never becomes runnable."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path


def held(root):
    try:
        (root / "hold-upstream").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def initialize(db):
    """Called under the relay's exclusive worker lock or on a cold copy."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS delivery(
            job_id TEXT PRIMARY KEY REFERENCES jobs(id),
            phase TEXT NOT NULL CHECK(phase IN
                ('ready','leased','unknown','quarantined','failed','done','expired')),
            reason TEXT NOT NULL, lease TEXT, original_digest TEXT NOT NULL,
            original_scope TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS relay_breaker(
            slot INTEGER PRIMARY KEY CHECK(slot=1), reason TEXT NOT NULL, opened REAL NOT NULL)""")
        pending = list(db.execute("""SELECT id,digest,state,privacy_revision FROM jobs
            WHERE NOT EXISTS (SELECT 1 FROM delivery WHERE job_id=jobs.id)"""))
        if pending and not held(Path(db.execute("PRAGMA database_list").fetchone()[2]).parent):
            raise ValueError("Untracked jobs require an upstream hold")
        for key, digest, state, scope in pending:
            if state in ("running", "queued"):
                payload = db.execute("SELECT payload FROM jobs WHERE id=?", (key,)).fetchone()[0]
                if not isinstance(payload, bytes) or hashlib.sha256(payload).hexdigest() != digest:
                    raise ValueError("Unverified legacy request")
            phase = {"queued": "quarantined", "running": "unknown"}.get(state, state)
            db.execute("INSERT INTO delivery VALUES (?,?,?,NULL,?,?)",
                       (key, phase, "legacy", digest, scope))
        db.execute("""UPDATE delivery SET phase='unknown',reason='interrupted',lease=NULL
                      WHERE phase='leased'""")
        if db.execute("""SELECT 1 FROM delivery d LEFT JOIN jobs j ON d.job_id=j.id
                       WHERE j.id IS NULL OR d.original_digest!=j.digest
                       OR d.original_scope!=j.privacy_revision LIMIT 1""").fetchone():
            raise ValueError("Queue identity mismatch")


def cold_root(root, *targets):
    """Deliberate copy-only opt-in, never use paths.root() as an implicit target."""
    root = Path(root).absolute()
    if (root != root.resolve() or root == (Path.home() / ".openchronicle").resolve()
            or not root.is_dir() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077):
        raise ValueError("Expected a private offline copy")
    for name in (".offline-copy", *targets):
        p = root / name
        if (not p.is_relative_to(root) or p.resolve() != p or not stat.S_ISREG(p.lstat().st_mode)
                or p.stat().st_nlink != 1 or p.stat().st_uid != os.getuid()):
            raise ValueError("Unsafe recovery input")
        if str(p).endswith((".sqlite3", ".db")):
            for ext in ("-wal", "-journal", "-shm"):
                extra = Path(str(p) + ext)
                if extra.is_symlink() or extra.exists() and extra.stat().st_size:
                    raise ValueError("Expected a checkpointed database")
    if (root / ".offline-copy").read_bytes() != b"isolated-v1\n":
        raise ValueError("Missing offline acknowledgement")
    return root


def isolate(root):
    root = cold_root(root, "pa-shared-queue/queue.sqlite3", "pa-shared-queue/hold-upstream")
    db_path = root / "pa-shared-queue/queue.sqlite3"
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Damaged queue")
        initialize(db)
        return dict(db.execute("SELECT phase,count(*) FROM delivery GROUP BY phase"))
