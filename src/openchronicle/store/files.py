"""Markdown memory file I/O — read, write, parse frontmatter, parse entries."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import tempfile
import threading
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import frontmatter

from .. import paths


def atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically.

    A crash between writing the temp file and the rename leaves the
    original file untouched; a crash after the rename leaves the new
    file fully written. ``os.replace`` is atomic on POSIX (and on
    Windows for files on the same volume). The temp file lives in the
    target's parent directory so the rename is a same-filesystem move.

    Without this, a daemon SIGKILL / OOM / power loss in the middle of
    ``Path.write_text`` truncates the file — frontmatter or entry text
    half-written, the next read fails to parse.

    Permissions are preserved when overwriting an existing file.
    Newly created files keep ``mkstemp``'s 0o600 default — which is
    appropriate for private memory data; the previous code path
    inherited the umask default (typically 0o644).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        # Preserve permissions of the existing file so updates don't
        # silently flip group/other-read bits set by the user.
        with contextlib.suppress(FileNotFoundError):
            os.chmod(tmp_path, path.stat().st_mode & 0o7777)
        os.replace(tmp_path, path)
        # Persist the directory entry so a power loss right after the
        # rename can't leave the dir pointing at neither old nor new.
        # macOS APFS sometimes returns EINVAL on directory fsync; the
        # call is best-effort — failure here is strictly less safe than
        # success, never less safe than skipping.
        with contextlib.suppress(OSError):
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise

VALID_PREFIXES = ("user-", "project-", "tool-", "topic-", "person-", "org-", "event-")


# Per-path mutex registry. The reducer fires from a daemon thread per
# session, and the daily-tick + on-demand classifiers can fire in
# parallel, so two threads can both call ``append_entry`` (or supersede)
# on the same memory file. Without serialization the read-modify-write
# in those functions silently loses one of the writes — both threads
# read the same base, both write a "+1 entry" version, and the second
# write wins. The FTS index, written outside the file, ends up holding
# rows for entries that don't exist on disk.
#
# The fix is in-process (the daemon is single-process; CLI commands
# don't write memory files), per-path (so unrelated files don't
# serialize), and bounded (one Lock per memory file ≈ a few hundred
# entries lifetime, dozens of bytes each).
_lock_registry_lock = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}


def identity(name: str) -> str:
    """One portable writer and lookup identity. Never silently merge collisions."""
    return unicodedata.normalize("NFC", name).casefold()


def lock_key(path: Path) -> str:
    return str(path.parent.resolve() / identity(path.name))


def physical_names(folder: Path) -> dict[str, Path]:
    if folder.is_symlink():
        raise ValueError("linked memory directory")
    names = {}
    if folder.exists():
        for p in folder.iterdir():
            if p.suffix.casefold() != ".md":
                continue
            key = identity(p.name)
            if key in names:
                raise ValueError("ambiguous memory identity")
            names[key] = p
    return names


def verified_path(path: Path) -> Path:
    # Use a single non-following lookup. A reader racing an atomic replace
    # can observe a just-detached regular inode with zero links on macOS.
    # Only a fresh, regular single-link result can validate its replacement.
    for attempt in range(3):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not attempt:
                return path  # a new file, still rechecked under the writer lock
            break
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            break
        if info.st_nlink == 1:
            return path
    raise ValueError("unsafe memory link")


def _lock_for(path: Path) -> threading.Lock:
    """Return the threading.Lock that guards write access to ``path``.

    Normalizes the leaf before keying so a relative and an absolute spelling
    of the same file map to the same lock. ``resolve(strict=False)`` works
    on non-existent paths (the file may not be created yet) and is called
    outside the registry lock so a slow stat doesn't stall other threads.
    """
    key = lock_key(path)
    with _lock_registry_lock:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _path_locks[key] = lock
        return lock


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialize writers from daemon workers and separate CLI processes."""
    from ..session.store import processing_lock

    with processing_lock("memory catalog"), _lock_for(path), processing_lock("memory file " + lock_key(path)):
        yield

ENTRY_HEADING_RE = re.compile(
    r"^##\s*\[(?P<ts>[^\]]+)\]\s*\{id:\s*(?P<id>[a-zA-Z0-9\-]+)\}(?P<tags>[^\n]*)$",
    re.MULTILINE,
)


@dataclass
class ParsedEntry:
    id: str
    timestamp: str
    tags: list[str]
    heading_line: str
    body: str
    superseded_by: str | None = None


@dataclass
class ParsedFile:
    path: Path
    description: str
    tags: list[str]
    status: str
    created: str
    updated: str
    entry_count: int
    needs_compact: bool
    entries: list[ParsedEntry] = field(default_factory=list)
    raw_frontmatter: dict[str, Any] = field(default_factory=dict)


def memory_path(name: str) -> Path:
    """Resolve a logical memory filename to an absolute path inside memory_dir()."""
    if "/" in name or "\\" in name:
        raise ValueError(f"memory path must not contain slashes: {name!r}")
    if not name.casefold().endswith(".md"):
        name = name + ".md"
    folder = paths.memory_dir()
    names = physical_names(folder)
    return verified_path(names.get(identity(name), folder / name))


def validate_prefix(name: str) -> str:
    stem = identity(name).removesuffix(".md")
    for p in VALID_PREFIXES:
        if stem.startswith(p) and len(stem) > len(p):
            return p.rstrip("-")
    raise ValueError(
        f"filename {name!r} must start with one of: {', '.join(VALID_PREFIXES)}"
    )


def today() -> str:
    return date.today().isoformat()


def default_frontmatter(*, description: str, tags: list[str]) -> dict[str, Any]:
    return {
        "description": description,
        "tags": tags,
        "status": "active",
        "created": today(),
        "updated": today(),
        "entry_count": 0,
        "needs_compact": False,
    }


def write_file(path: Path, fm: dict[str, Any], body: str) -> None:
    post = frontmatter.Post(content=body, **fm)
    text = frontmatter.dumps(post) + ("\n" if not body.endswith("\n") else "")
    atomic_write_text(path, text)


def read_file(path: Path) -> ParsedFile:
    if not path.exists():
        raise FileNotFoundError(path)
    post = frontmatter.load(path)
    fm = dict(post.metadata)
    body = post.content
    entries = _parse_entries(body)
    return ParsedFile(
        path=path,
        description=str(fm.get("description", "")),
        tags=list(fm.get("tags", []) or []),
        status=str(fm.get("status", "active")),
        created=str(fm.get("created", "")),
        updated=str(fm.get("updated", "")),
        entry_count=len(entries),
        needs_compact=bool(fm.get("needs_compact", False)),
        entries=entries,
        raw_frontmatter=fm,
    )


def _parse_entries(body: str) -> list[ParsedEntry]:
    entries: list[ParsedEntry] = []
    matches = list(ENTRY_HEADING_RE.finditer(body))
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        tag_str = m.group("tags") or ""
        raw_tags = [t.strip() for t in tag_str.split() if t.strip().startswith("#")]
        tags = [t[1:] for t in raw_tags]  # strip leading #
        superseded_by = None
        for t in tags:
            if t.startswith("superseded-by:"):
                superseded_by = t.split(":", 1)[1]
                break
        entries.append(
            ParsedEntry(
                id=m.group("id"),
                timestamp=m.group("ts"),
                tags=tags,
                heading_line=m.group(0),
                body=body[start:end].strip("\n"),
                superseded_by=superseded_by,
            )
        )
    return entries


def render_heading(*, timestamp: str, entry_id: str, tags: list[str]) -> str:
    tag_part = "".join(f" #{t}" for t in tags) if tags else ""
    return f"## [{timestamp}] {{id: {entry_id}}}{tag_part}"


def render_file(
    *, fm: dict[str, Any], entries: list[ParsedEntry], header_lines: list[str] | None = None
) -> str:
    parts: list[str] = []
    if header_lines:
        parts.extend(header_lines)
        parts.append("")
    for e in entries:
        parts.append(e.heading_line)
        if e.body:
            parts.append(e.body)
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def update_frontmatter(path: Path, updates: dict[str, Any]) -> None:
    with file_lock(path):
        post = frontmatter.load(path)
        post.metadata.update(updates)
        atomic_write_text(path, frontmatter.dumps(post) + "\n")


def list_memory_files() -> list[Path]:
    if not paths.memory_dir().exists():
        return []
    return sorted(verified_path(p) for k, p in physical_names(paths.memory_dir()).items() if k != "index.md")
