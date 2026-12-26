import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from openchronicle import paths
from openchronicle.mcp.server import _read_memory
from openchronicle.store import entries, files, fts
from openchronicle.store.reconcile import reconcile

NAME = "topic-Mixed.md"
ALIAS = "topic-mixed.md"


def seed(root):
    root.chmod(0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")
    with fts.cursor() as c:
        first = entries.append_entry(c, name=NAME, content="alpha", tags=["x"], create_description="example")
        second = entries.append_entry(c, name=ALIAS, content="beta", tags=["y"])
    return first, second


def test_alias_read_search_lock_duplicate_and_supersede(ac_root):
    first, second = seed(ac_root)
    p = files.memory_path(NAME)
    assert files._lock_for(p) is files._lock_for(p.with_name(ALIAS))
    assert files.lock_key(p) == files.lock_key(p.with_name(ALIAS))
    assert files.identity("e\u0301") == files.identity("É")
    with fts.cursor() as c:
        assert files.memory_path(ALIAS).name == NAME
        assert fts.get_file(c, ALIAS).entry_count == 2
        assert _read_memory(c, path=ALIAS)["path"] == NAME
        assert fts.search(c, query="alpha", path_patterns=[ALIAS])[0].id == first
        with pytest.raises(entries.EntryAlreadyExists):
            entries.append_entry(c, name=ALIAS, content="beta", tags=[], check_duplicate=True)
        replacement = entries.supersede_entry(c, name=ALIAS, old_entry_id=second, new_content="gamma", reason="edit")
        assert entries.rebuild_index(c) == (1, 3)
        assert fts.search(c, query="gamma", path_patterns=["topic-mi*"])[0].id == replacement
        with pytest.raises(entries.EntryAlreadyExists):
            entries.supersede_entry(c, name=NAME, old_entry_id=second, new_content="gamma",
                                    reason="edit", check_duplicate=True)


def test_mixed_writers_serialize(ac_root):
    seed(ac_root)

    def write(i):
        with fts.cursor() as c:
            return entries.append_entry(c, name=NAME if i % 2 else ALIAS, content=str(i), tags=[])

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(write, range(12)))) == 12
    with fts.cursor() as c:
        assert entries.rebuild_index(c) == (1, 14)
        assert len(files.list_memory_files()) == 1


def test_no_rebuild_over_missing_then_verified_resume(ac_root, monkeypatch):
    ids = seed(ac_root)
    p = files.memory_path(NAME)
    p.unlink()
    with fts.cursor() as c:
        with pytest.raises(ValueError):
            entries.rebuild_index(c)
        with pytest.raises(ValueError):
            entries.create_file(c, name=ALIAS, tags=[], description="invalid")
        assert c.execute("SELECT count(*) FROM entries").fetchone()[0] == 2
    real = files.atomic_write_text

    def interrupt(path, text):
        real(path, text)
        raise OSError("interrupted after rename")

    with monkeypatch.context() as m:
        m.setattr(files, "atomic_write_text", interrupt)
        with pytest.raises(OSError):
            reconcile(ac_root)
    saved = p.read_bytes()
    assert reconcile(ac_root)["reconstructed"] == 0
    assert p.read_bytes() == saved
    assert [e.id for e in files.read_file(p).entries] == list(ids)
    with fts.cursor() as c:
        assert c.execute("SELECT count(recovered_sha) FROM memory_provenance").fetchone()[0] == 1


def test_reconcile_alias_and_catalog_idempotent(ac_root):
    _, other = seed(ac_root)
    with fts.cursor() as c:
        c.execute("UPDATE entries SET path=? WHERE id=?", (ALIAS, other))
        c.execute("INSERT INTO files SELECT ?,prefix,description,tags,status,entry_count,created,updated,needs_compact FROM files",
                  (ALIAS,))
        c.execute("UPDATE files SET entry_count=1 WHERE path=?", (NAME,))
        with pytest.raises(ValueError):
            entries.append_entry(c, name=ALIAS, content="conflict", tags=[])
    assert reconcile(ac_root)["aliases"] == 1
    assert reconcile(ac_root)["aliases"] == 0
    with fts.cursor() as c:
        assert fts.get_file(c, NAME).entry_count == 2
        assert c.execute("SELECT count(*) FROM memory_provenance").fetchone()[0] == 2
        assert fts.search(c, query="beta", path_patterns=[ALIAS])[0].id == other


@pytest.mark.parametrize("hazard", ["hardlink", "symlink", "conflict", "ambiguous", "superseded"])
def test_refuse_uncertain_source(ac_root, hazard):
    seed(ac_root)
    p = files.memory_path(NAME)
    if hazard == "hardlink":
        os.link(p, p.with_suffix(".linked"))
    if hazard == "symlink":
        saved = p.with_suffix(".saved")
        p.rename(saved)
        p.symlink_to(saved)
    if hazard == "conflict":
        p.write_text(p.read_text().replace("beta", "different"))
    if hazard == "ambiguous":
        p.with_name("topic-ß.md").touch()
        p.with_name("topic-ss.md").touch()
    if hazard == "superseded":
        p.unlink()
        with fts.cursor() as c:
            c.execute("UPDATE entries SET superseded=1")
    with pytest.raises(ValueError):
        reconcile(ac_root)


def test_rollback_including_non_classifier_append_on_collision(ac_root, monkeypatch):
    first, _ = seed(ac_root)
    monkeypatch.setattr(entries, "make_id", lambda _: first)
    p = files.memory_path(NAME)
    before = p.read_bytes()
    with fts.cursor() as c:
        with pytest.raises(sqlite3.IntegrityError):
            entries.append_entry(c, name=ALIAS, content="collision", tags=[])
        assert p.read_bytes() == before
        assert fts.get_file(c, NAME).entry_count == 2

@pytest.mark.parametrize("replaced", [True, False])
def test_detached_inode_rechecks_only_a_safe_replacement(ac_root, monkeypatch, replaced):
    from pathlib import Path
    from types import SimpleNamespace

    seed(ac_root)
    path = files.memory_path(ALIAS)
    real = Path.stat
    reads = []

    def stat_at_swap(self, *args, **kwargs):
        info = real(self, *args, **kwargs)
        if self != path:
            return info
        reads.append(kwargs.get("follow_symlinks", True))
        # Lookup started before rename, but this inode was detached by the
        # time the kernel returned its link count. Never trust that inode.
        if not replaced or len(reads) == 1 or reads[-1]:
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=0)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat_at_swap)
        if replaced:
            assert files.verified_path(path) == path
            assert reads == [False, False]
        else:
            with pytest.raises(ValueError):
                files.verified_path(path)
            assert 1 <= len(reads) <= 4


def test_fresh_inode_does_not_allow_links_or_directories(ac_root):
    seed(ac_root)
    path = files.memory_path(NAME)
    sibling = path.with_suffix(".link")
    sibling.symlink_to(path)
    with pytest.raises(ValueError):
        files.verified_path(sibling)
    with pytest.raises(ValueError):
        files.verified_path(path.parent)
    twin = path.with_suffix(".hard")
    os.link(path, twin)
    for item in (path, twin):
        with pytest.raises(ValueError):
            files.verified_path(item)
