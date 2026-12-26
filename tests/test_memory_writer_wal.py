"""A capture or heartbeat may update the WAL while the classifier checks an ID."""
import sqlite3

import pytest

from openchronicle.store import entries, files, fts

TARGET = "topic-wal.md"


def test_other_writer_cannot_invalidate_classifier_snapshot(ac_root):
    with fts.cursor() as primary, fts.cursor() as background:
        entries.create_file(primary, name=TARGET, description="Synthetic", tags=[])
        background.execute("CREATE TABLE probe(n INTEGER)")
        background.execute("PRAGMA busy_timeout=0")
        attempts = []

        def interleave(sql):
            # SQLite calls this after the uniqueness SELECT and before the FTS insert.
            if sql.lstrip().startswith("INSERT INTO entries(") and not attempts:
                try:
                    background.execute("INSERT INTO probe VALUES (1)")
                except sqlite3.OperationalError as exc:
                    attempts.append(exc.sqlite_errorcode)
                else:
                    attempts.append(0)

        primary.set_trace_callback(interleave)
        try:
            try:
                key = entries.append_entry(primary, name=TARGET, content="Synthetic", tags=[])
            except sqlite3.OperationalError as exc:
                pytest.fail(f"lost the writer slot with {exc.sqlite_errorname}")
        finally:
            primary.set_trace_callback(None)
        assert attempts == [sqlite3.SQLITE_BUSY]
        assert not primary.in_transaction and not background.in_transaction
        background.execute("INSERT INTO probe VALUES (1)")
        assert background.execute("SELECT count(*) FROM probe").fetchone()[0] == 1
        assert [e.id for e in files.read_file(files.memory_path(TARGET)).entries] == [key]
        assert [r[0] for r in background.execute("SELECT id FROM entries WHERE path=?", (TARGET,))] == [key]


def test_contention_before_publish_changes_neither_file_nor_index(ac_root, monkeypatch):
    with fts.cursor() as primary, fts.cursor() as busy:
        path = entries.create_file(primary, name=TARGET, description="Synthetic", tags=[])
        original = path.read_bytes()
        primary.execute("PRAGMA busy_timeout=0")
        busy.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as m:
            m.setattr(files, "atomic_write_text", lambda *a: pytest.fail("published before reserving index"))
            with pytest.raises(sqlite3.OperationalError):
                entries.append_entry(primary, name=TARGET, content="First", tags=[])
        assert original == path.read_bytes() and not primary.in_transaction
        busy.rollback()
        entries.append_entry(primary, name=TARGET, content="First", tags=[])
        assert len(files.read_file(path).entries) == 1
        assert primary.execute("SELECT count(*) FROM entries WHERE path=?", (TARGET,)).fetchone()[0] == 1


def test_nested_failure_does_not_end_callers_transaction(ac_root, monkeypatch):
    with fts.cursor() as db:
        path = entries.create_file(db, name=TARGET, description="Synthetic", tags=[])
        original = path.read_bytes()
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE files SET status='active' WHERE path=?", (TARGET,))

        def broken(*a, **kwargs):
            raise sqlite3.OperationalError("simulated failure")

        with monkeypatch.context() as m:
            m.setattr(fts, "upsert_file", broken)
            with pytest.raises(sqlite3.OperationalError):
                entries.append_entry(db, name=TARGET, content="First", tags=[])
        assert db.in_transaction and path.read_bytes() == original
        assert not db.execute("SELECT id FROM entries WHERE path=?", (TARGET,)).fetchone()
        entries.append_entry(db, name=TARGET, content="First", tags=[])
        assert db.in_transaction
        db.commit()
        assert len(files.read_file(path).entries) == 1
