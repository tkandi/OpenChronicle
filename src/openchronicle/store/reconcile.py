"""Preserve original catalog provenance and reconstruct only verifiable Markdown."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing

import frontmatter

from .. import paths
from ..queue_guard import cold_root
from . import entries, files


def _render(row, items):
    if (not items or len(items) != row["entry_count"] or any(e["superseded"] for e in items)
            or not row["description"] or any(not e["content"].strip() for e in items)):
        raise ValueError("insufficient reconstruction evidence")
    fm = {k: row[k] for k in ("description", "status", "created", "updated", "entry_count")}
    fm.update(tags=row["tags"].split(), needs_compact=bool(row["needs_compact"]),
              recovered_from="local-index-v1")
    parts = []
    for e in items:
        heading = files.render_heading(timestamp=e["timestamp"], entry_id=e["id"], tags=e["tags"].split())
        parts.append(heading + "\n" + e["content"])
    raw = frontmatter.dumps(frontmatter.Post(content="\n\n".join(parts), **fm)) + "\n"
    parsed = files._parse_entries(frontmatter.loads(raw).content)
    if len(parsed) != len(items) or any(
        a.id != b["id"] or a.tags != b["tags"].split() or not entries.compatible_entry(b, a)
        for a, b in zip(parsed, items, strict=True)
    ):
        raise ValueError("non-round-trippable reconstruction")
    return raw


def reconcile(root):
    root = cold_root(root, "index.db")
    if root != paths.root() or not (root / "memory").is_dir():
        raise ValueError("unbound offline root")
    with closing(sqlite3.connect((root / "index.db").as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS memory_provenance(
                   original TEXT PRIMARY KEY, canonical TEXT, metadata TEXT, ids TEXT, recovered_sha TEXT)""")
        records = defaultdict(list)
        by_file = defaultdict(list)
        seen = set()
        for f in db.execute("SELECT * FROM files"):
            files.validate_prefix(f["path"])
            records[files.identity(f["path"])].append(f)
        for item in db.execute("SELECT * FROM entries ORDER BY timestamp,rowid"):
            if item["id"] in seen:
                raise ValueError("nonunique entry id")
            seen.add(item["id"])
            by_file[files.identity(item["path"])].append(item)
        names = files.physical_names(root / "memory")
        if (set(by_file) | set(names) - {"index.md"}) - set(records):
            raise ValueError("unaccounted entry or file")
        pending = []
        totals = dict(reconstructed=0, aliases=0, corrected_counts=0, entries=len(seen))
        for key, rows in records.items():
            items = by_file[key]
            physical = names.get(key)
            if any("/" in r["path"] or "\\" in r["path"] for r in rows):
                raise ValueError("invalid path")
            if physical is None:
                if len(rows) != 1:
                    raise ValueError("ambiguous missing file")
                path = files.memory_path(rows[0]["path"])
                raw = _render(rows[0], items)
                pending.append((path, raw))
                totals["reconstructed"] += 1
            else:
                path = files.verified_path(physical)
                parsed = files.read_file(path)
                by_id = {e.id: e for e in parsed.entries}
                if (len(parsed.entries) != len(by_id) or set(by_id) != {e["id"] for e in items}
                        or any(not entries.compatible_entry(e, by_id[e["id"]]) for e in items)):
                    raise ValueError("conflicting memory evidence")
                if any(r["description"] != parsed.description for r in rows):
                    raise ValueError("conflicting metadata")
                raw = None
                if parsed.raw_frontmatter.get("recovered_from") == "local-index-v1":
                    candidate = _render(rows[0], items)
                    if path.read_bytes() == candidate.encode():
                        raw = candidate  # resume an interruption after atomic creation
            if not any(r["path"] == path.name for r in rows):
                raise ValueError("no canonical catalog row")
            if any(e["path"] not in {r["path"] for r in rows} for e in items):
                raise ValueError("unmapped entry alias")
            for row in rows:
                old = row["path"]
                if old == path.name and row["entry_count"] == len(items) and raw is None:
                    continue
                ids = [e["id"] for e in items if e["path"] == old]
                db.execute("INSERT OR IGNORE INTO memory_provenance VALUES(?,?,?,?,?)",
                           (old, path.name, json.dumps(dict(row)), json.dumps(ids),
                            hashlib.sha256(raw.encode()).hexdigest() if raw else None))
                if old != path.name:
                    db.execute("UPDATE entries SET path=? WHERE path=?", (path.name, old))
                    db.execute("DELETE FROM files WHERE path=?", (old,))
                    totals["aliases"] += 1
                elif row["entry_count"] != len(items):
                    db.execute("UPDATE files SET entry_count=? WHERE path=?", (len(items), old))
                    totals["corrected_counts"] += 1
        for path, raw in pending:
            with files.file_lock(path):
                if files.memory_path(path.name).exists():
                    raise ValueError("concurrent recovery")
                files.atomic_write_text(path, raw)
                if path.read_bytes() != raw.encode():
                    raise ValueError("incomplete reconstruction")
        return totals
