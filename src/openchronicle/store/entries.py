"""Entry-level operations: create file, append, supersede. Syncs FTS5 on every write."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import frontmatter

from ..logger import get
from . import files as files_mod
from . import fts

logger = get("openchronicle.store")


class EntryAlreadyExists(Exception):
    def __init__(self, entry_id: str):
        super().__init__("memory entry already exists")
        self.entry_id = entry_id


def _now_iso_minute() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M")


def make_id(timestamp: str) -> str:
    """YYYYMMDD-HHMM-<6-hex>.

    6 hex chars (24 bits) keeps collision probability <0.1% within a single
    minute even under heavy batched writes.
    """
    compact = timestamp.replace("-", "").replace(":", "").replace("T", "-")[:13]
    salt = hashlib.blake2s(os.urandom(8), digest_size=3).hexdigest()
    return f"{compact}-{salt}"


def _ensure_prefix(path_name: str) -> str:
    return files_mod.validate_prefix(path_name)


def check_catalog(conn, path):
    rows = [r[0] for r in conn.execute("SELECT path FROM files")
            if files_mod.identity(r[0]) == files_mod.identity(path.name)]
    if rows and (rows != [path.name] or not path.is_file()):
        raise ValueError("unresolved catalog identity, reconcile offline first")


def create_file(
    conn: sqlite3.Connection, *, name: str, description: str, tags: list[str]
) -> Path:
    if not description.strip():
        raise ValueError("description is required")
    prefix = _ensure_prefix(name)
    path = files_mod.memory_path(name)
    # Lock around the exists-check + write so two concurrent classifiers
    # deciding to create the same file don't both pass the check and have
    # the second clobber the first's freshly written content.
    with files_mod.file_lock(path):
        path = files_mod.memory_path(name)
        check_catalog(conn, path)
        if path.exists():
            raise FileExistsError(f"{path.name} already exists")

        with _indexed_write(conn, path):
            fm = files_mod.default_frontmatter(description=description, tags=tags)
            files_mod.write_file(path, fm, body="")
            fts.upsert_file(
                conn,
                fts.FileRow(
                    path=path.name,
                    prefix=prefix,
                    description=description,
                    tags=" ".join(tags),
                    status="active",
                    entry_count=0,
                    created=fm["created"],
                    updated=fm["updated"],
                    needs_compact=0,
                ),
            )
    logger.info("created file: %s", path.name)
    return path


@contextlib.contextmanager
def _indexed_write(conn: sqlite3.Connection, path: Path, previous: str | None = None):
    """Roll back both halves of a failed classifier write under the file lock."""
    # A top-level SAVEPOINT is deferred. A WAL commit on another connection
    # between the ID lookup and INSERT then invalidates our read snapshot.
    # Reserve the writer before publishing any Markdown, inside the file lock.
    nested = conn.in_transaction
    conn.execute("SAVEPOINT create_memory_entry" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("RELEASE create_memory_entry" if nested else "COMMIT")
    except BaseException:
        try:
            if conn.in_transaction:
                if nested:
                    conn.execute("ROLLBACK TO create_memory_entry")
                    conn.execute("RELEASE create_memory_entry")
                else:
                    conn.rollback()
        finally:
            if previous is None:
                path.unlink(missing_ok=True)
            elif path.read_text() != previous:
                files_mod.atomic_write_text(path, previous)
        raise


def _check_duplicate(conn: sqlite3.Connection, path: Path, markdown: str, body: str) -> None:
    for entry in files_mod._parse_entries(markdown):
        if entry.superseded_by or _body_is_striked(entry.body) or entry.body.strip() != body:
            continue
        if not conn.execute(
            "SELECT 1 FROM entries WHERE path=? AND id=? AND content=? AND superseded=0",
            (path.name, entry.id, body),
        ).fetchone():
            raise sqlite3.IntegrityError("matching Markdown entry is missing from the index")
        raise EntryAlreadyExists(entry.id)


def append_entry(
    conn: sqlite3.Connection,
    *,
    name: str,
    content: str,
    tags: list[str],
    soft_limit_tokens: int | None = None,
    create_description: str | None = None,
    check_duplicate: bool = False,
) -> str:
    """Append an entry, optionally checking for an identical active entry under the lock."""
    path = files_mod.memory_path(name)
    prefix = _ensure_prefix(name)

    ts = _now_iso_minute()
    entry_id = make_id(ts)
    heading = files_mod.render_heading(timestamp=ts, entry_id=entry_id, tags=tags)
    body = content.strip()
    if create_description is not None and (not create_description.strip() or not body):
        raise ValueError("new memory files require a description and a first entry")

    # Lock the read-modify-write so a concurrent classifier appending to
    # the same file can't read the same base, append, and clobber this
    # write — both writes claim "+1 entry" but only one entry survives
    # while the FTS index keeps both, leaving file/index inconsistent.
    with files_mod.file_lock(path):
        path = files_mod.memory_path(name)
        check_catalog(conn, path)
        if path.exists():
            if create_description is not None and not check_duplicate:
                raise FileExistsError(f"{path.name} already exists")
            previous = path.read_text()
            post = frontmatter.loads(previous)
            if check_duplicate:
                _check_duplicate(conn, path, post.content, body)
            if create_description is not None:
                raise FileExistsError(f"{path.name} already exists")
            index_transaction = (
                _indexed_write(conn, path, previous)
            )
        else:
            if create_description is None:
                raise FileNotFoundError(f"{path.name} does not exist; call create_file first")
            post = frontmatter.Post(
                content="", **files_mod.default_frontmatter(description=create_description, tags=tags),
            )
            index_transaction = _indexed_write(conn, path)
        current = post.content.rstrip()
        new_block = f"\n\n{heading}\n{body}\n" if current else f"{heading}\n{body}\n"
        post.content = current + new_block
        post.metadata["entry_count"] = len(files_mod._parse_entries(post.content))
        post.metadata["updated"] = files_mod.today()

        # Soft limit check
        if soft_limit_tokens is not None:
            est_tokens = len(post.content) // 4
            if est_tokens > soft_limit_tokens and not post.metadata.get("needs_compact"):
                post.metadata["needs_compact"] = True
                logger.info("flagged %s for compact (est %d tokens > %d)",
                            path.name, est_tokens, soft_limit_tokens)

        with index_transaction:
            files_mod.atomic_write_text(path, frontmatter.dumps(post) + "\n")

            # Keep the Markdown update and its index writes under the same file lock.
            fts.insert_entry(
                conn,
                id=entry_id,
                path=path.name,
                prefix=prefix,
                timestamp=ts,
                tags=" ".join(tags),
                content=body,
                superseded=0,
            )
            fts.upsert_file(
                conn,
                fts.FileRow(
                    path=path.name,
                    prefix=prefix,
                    description=str(post.metadata.get("description", "")),
                    tags=" ".join(post.metadata.get("tags", []) or []),
                    status=str(post.metadata.get("status", "active")),
                    entry_count=int(post.metadata.get("entry_count", 0)),
                    created=str(post.metadata.get("created", "")),
                    updated=str(post.metadata.get("updated", "")),
                    needs_compact=1 if post.metadata.get("needs_compact") else 0,
                ),
            )
    return entry_id


def supersede_entry(
    conn: sqlite3.Connection,
    *,
    name: str,
    old_entry_id: str,
    new_content: str,
    reason: str,
    tags: list[str] | None = None,
    check_duplicate: bool = False,
) -> str:
    """Mark old entry superseded and append the new one. Returns new entry id."""
    path = files_mod.memory_path(name)
    if not path.exists():
        raise FileNotFoundError(path.name)

    # Same shape as append_entry: read-modify-write on a markdown file
    # plus an FTS update. Holding the lock across both halves keeps
    # readers from seeing a state where the file has the new entry but
    # FTS still doesn't (or vice versa).
    with files_mod.file_lock(path):
        path = files_mod.memory_path(name)
        check_catalog(conn, path)
        parsed = files_mod.read_file(path)
        target = next((e for e in parsed.entries if e.id == old_entry_id), None)
        if target is None:
            raise ValueError(f"entry {old_entry_id} not found in {path.name}")

        if check_duplicate and target.superseded_by:
            # Replaying a partially completed classification must not fork a
            # replacement chain. Verify both the link and the indexed body.
            replacement = next((e for e in parsed.entries if e.id == target.superseded_by), None)
            body = new_content.strip()
            if (replacement is None or replacement.superseded_by
                    or not replacement.body.startswith(f"{body}\n<!-- supersedes: {old_entry_id};")):
                raise ValueError("entry already superseded by a different replacement")
            if not conn.execute(
                "SELECT 1 FROM entries WHERE path=? AND id=? AND content=? AND superseded=0 "
                "AND EXISTS (SELECT 1 FROM entries WHERE path=? AND id=? AND superseded=1)",
                (path.name, replacement.id, body, path.name, old_entry_id),
            ).fetchone():
                raise sqlite3.IntegrityError("replacement missing from the index")
            raise EntryAlreadyExists(replacement.id)

        # Build replacement heading and body in the file
        ts = _now_iso_minute()
        new_id = make_id(ts)

        new_heading = files_mod.render_heading(
            timestamp=ts, entry_id=new_id, tags=tags or target.tags
        )

        # Modify file text directly to preserve formatting
        previous = text = path.read_text()
        # 1) append #superseded-by to old heading (only if not already present)
        old_heading = target.heading_line
        if f"superseded-by:{new_id}" not in old_heading:
            updated_heading = old_heading.rstrip() + f" #superseded-by:{new_id}"
            text = text.replace(old_heading, updated_heading, 1)
        # 2) wrap old body in ~~...~~ (only if not already)
        if target.body and not target.body.startswith("~~"):
            striked = "~~" + target.body.strip() + "~~"
            start = text.index(updated_heading if f"superseded-by:{new_id}" not in old_heading else old_heading)
            text = text[:start] + text[start:].replace(target.body, striked, 1)

        # 3) Append the new entry at the end
        body = new_content.strip()
        new_block = f"\n\n{new_heading}\n{body}\n<!-- supersedes: {old_entry_id}; reason: {reason} -->\n"
        if not text.endswith("\n"):
            text += "\n"
        text += new_block

        # Fold the metadata bump (entry_count, updated) into a SINGLE write
        # via in-memory parse (frontmatter.loads), so the lock holds across
        # one atomic write rather than two writes with a reload between.
        post = frontmatter.loads(text)
        post.metadata["entry_count"] = len(files_mod._parse_entries(post.content))
        post.metadata["updated"] = files_mod.today()
        transaction = _indexed_write(conn, path, previous)
        with transaction:
            files_mod.atomic_write_text(path, frontmatter.dumps(post) + "\n")

            # FTS
            fts.mark_superseded(conn, old_entry_id)
            prefix = _ensure_prefix(name)
            fts.insert_entry(
                conn,
                id=new_id,
                path=path.name,
                prefix=prefix,
                timestamp=ts,
                tags=" ".join(tags or target.tags),
                content=body,
                superseded=0,
            )
            fts.upsert_file(
                conn,
                fts.FileRow(
                    path=path.name,
                    prefix=prefix,
                    description=str(post.metadata.get("description", "")),
                    tags=" ".join(post.metadata.get("tags", []) or []),
                    status=str(post.metadata.get("status", "active")),
                    entry_count=int(post.metadata.get("entry_count", 0)),
                    created=str(post.metadata.get("created", "")),
                    updated=str(post.metadata.get("updated", "")),
                    needs_compact=1 if post.metadata.get("needs_compact") else 0,
                ),
            )
    return new_id


def rebuild_index(conn: sqlite3.Connection) -> tuple[int, int]:
    """Atomically rebuild only when every pre-existing ID remains accounted for."""
    from ..session.store import processing_lock

    with processing_lock("memory catalog"):
        conn.execute("SAVEPOINT memory_rebuild")
        try:
            parsed_files = {}
            seen = {}
            for path in files_mod.list_memory_files():
                files_mod.validate_prefix(path.name)
                parsed = files_mod.read_file(path)
                parsed_files[path.name] = parsed
                for entry in parsed.entries:
                    if entry.id in seen:
                        raise ValueError("duplicate Markdown entry id")
                    seen[entry.id] = (path.name, entry)
            if any(r[0] not in parsed_files for r in conn.execute("SELECT path FROM files")):
                raise ValueError("missing or aliased memory file, reconcile an offline copy first")
            prior = {}
            for row in conn.execute("SELECT * FROM entries"):
                key = row["id"]
                if (key in prior or key not in seen or row["path"] != seen[key][0]
                        or not compatible_entry(row, seen[key][1])):
                    raise ValueError("conflicting or missing memory entry")
                prior[key] = row
            conn.execute("DELETE FROM entries")
            conn.execute("DELETE FROM files")
            for name, parsed in parsed_files.items():
                prefix = _ensure_prefix(name)
                fts.upsert_file(conn, fts.FileRow(
                    path=name, prefix=prefix, description=parsed.description, tags=" ".join(parsed.tags),
                    status=parsed.status, entry_count=len(parsed.entries), created=parsed.created,
                    updated=parsed.updated, needs_compact=int(parsed.needs_compact),
                ))
                for e in parsed.entries:
                    if e.id in prior:
                        fts.insert_entry(conn, **dict(prior[e.id]))
                    else:
                        fts.insert_entry(conn, id=e.id, path=name, prefix=prefix, timestamp=e.timestamp,
                                         tags=" ".join(e.tags), content=_strip_strike(e.body),
                                         superseded=int(bool(e.superseded_by or _body_is_striked(e.body))))
            conn.execute("RELEASE memory_rebuild")
            return len(parsed_files), len(seen)
        except BaseException:
            conn.execute("ROLLBACK TO memory_rebuild")
            conn.execute("RELEASE memory_rebuild")
            raise


def compatible_entry(row, entry):
    """Supersede annotations exist only in Markdown. Never reindex over new text."""
    if row["timestamp"] != entry.timestamp:
        return False
    body = entry.body.strip()
    if row["superseded"] and _body_is_striked(body):
        body = body[2:-2].strip()
    if entry.superseded_by and not row["superseded"]:
        return False
    original = row["content"].strip()
    return body == original or (body.startswith(original + "\n<!-- supersedes: ") and
                                re.fullmatch(r"\n<!-- supersedes: [^\n]+ -->", body[len(original):]))


_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)


def _body_is_striked(body: str) -> bool:
    stripped = body.strip()
    return stripped.startswith("~~") and stripped.endswith("~~")


def _strip_strike(body: str) -> str:
    return _STRIKE_RE.sub(r"\1", body)


def write_preset_files(conn: sqlite3.Connection) -> None:
    """Create user-profile.md and user-preferences.md if absent."""
    presets: dict[str, dict[str, Any]] = {
        "user-profile.md": {
            "description": (
                "User's identity, background, and long-term stable basic information "
                "(name, profession, languages, location, skill stack, etc.)"
            ),
            "tags": ["identity", "background"],
        },
        "user-preferences.md": {
            "description": (
                "User's preferences, habits, working style, and subjective tool choices"
            ),
            "tags": ["preferences"],
        },
    }
    for name, info in presets.items():
        if files_mod.memory_path(name).exists():
            continue
        with contextlib.suppress(FileExistsError):
            create_file(conn, name=name, description=info["description"], tags=info["tags"])
