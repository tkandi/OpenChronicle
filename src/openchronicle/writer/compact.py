"""Compact a memory file while preserving unique facts.

Workflow: LLM rewrites the file, then a noun-phrase-preservation check blocks
compressions that drop too many distinct tokens.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

import frontmatter

from ..config import Config
from ..logger import get
from ..prompts import load as load_prompt
from ..store import entries as entries_mod
from ..store import files as files_mod
from ..store import fts
from . import llama_cpp
from . import llm as llm_mod

logger = get("openchronicle.compact")

_UNIQUE_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{3,}")
_PRESERVATION_THRESHOLD = 0.95  # must keep ≥95% of unique tokens


@dataclass
class CompactResult:
    path: str
    accepted: bool
    before_tokens: int
    after_tokens: int
    before_unique: int
    after_unique: int
    preservation_ratio: float
    note: str = ""


def _unique_tokens(text: str) -> set[str]:
    return {t.lower() for t in _UNIQUE_TOKEN_RE.findall(text)}


def compact_file(cfg: Config, conn: sqlite3.Connection, *, name: str) -> CompactResult:
    path = files_mod.memory_path(name)
    if not path.exists():
        return CompactResult(name, False, 0, 0, 0, 0, 0.0, "file missing")

    original = path.read_text()
    before_unique = _unique_tokens(original)
    before_tokens = len(original) // 4

    using_llama = cfg.model_for("compact").llama_cpp
    try:
        if using_llama:
            new_text = _compact_duplicates(cfg, original)
        else:
            system = load_prompt("compact.md", language=cfg.writer.output_language)
            user = (
                "Compress this file. Output the full new Markdown including frontmatter.\n\n"
                "```markdown\n" + original + "\n```"
            )
            response = llm_mod.call_llm(cfg, "compact", messages=[
                {"role": "system", "content": system}, {"role": "user", "content": user},
            ])
            new_text = _unwrap_code_fence(llm_mod.extract_text(response).strip())
    except Exception as exc:  # noqa: BLE001
        logger.warning("compact failed (%s)", type(exc).__name__)
        return CompactResult(name, False, before_tokens, before_tokens,
                             len(before_unique), len(before_unique), 1.0,
                             f"compact failed ({type(exc).__name__})")

    if not new_text.startswith("---"):
        return CompactResult(
            name, False, before_tokens, len(new_text) // 4,
            len(before_unique), 0, 0.0, "response missing frontmatter — rejected",
        )

    try:
        compacted = frontmatter.loads(new_text)
    except Exception as exc:  # noqa: BLE001
        return CompactResult(
            name, False, before_tokens, len(new_text) // 4,
            len(before_unique), 0, 0.0, f"frontmatter parse error: {exc}",
        )
    compacted.metadata["needs_compact"] = False
    new_text = frontmatter.dumps(compacted) + "\n"
    compacted_entries = files_mod._parse_entries(compacted.content)
    prefix = files_mod.validate_prefix(path.name)

    after_unique = _unique_tokens(new_text)
    preserved = len(before_unique & after_unique)
    ratio = 1.0 if using_llama or not before_unique else preserved / len(before_unique)

    if not using_llama and ratio < _PRESERVATION_THRESHOLD:
        logger.warning(
            "compact rejected: %.1f%% preservation (need %.0f%%) — %s",
            ratio * 100, _PRESERVATION_THRESHOLD * 100, name,
        )
        return CompactResult(
            name, False, before_tokens, len(new_text) // 4,
            len(before_unique), len(after_unique), ratio,
            f"rejected: preservation {ratio:.1%} < {_PRESERVATION_THRESHOLD:.0%}",
        )

    # Accept only if the file is still the same one the LLM saw. The LLM call
    # can take tens of seconds; reducers/classifiers may append while it runs.
    # Overwriting after a stale read would silently drop those new entries.
    with files_mod.file_lock(path):
        path = files_mod.memory_path(name)
        entries_mod.check_catalog(conn, path)
        try:
            current = path.read_text()
        except FileNotFoundError:
            return CompactResult(
                name, False, before_tokens, before_tokens,
                len(before_unique), len(before_unique), 1.0,
                "file missing before writeback",
            )
        if current != original:
            logger.info("compact skipped: %s changed during LLM rewrite", name)
            return CompactResult(
                name, False, before_tokens, before_tokens,
                len(before_unique), len(before_unique), 1.0,
                "file changed during compact — retry later",
            )

        before = files_mod._parse_entries(frontmatter.loads(original).content)
        by_id = {e.id: e for e in before}
        incoming = {e.id: e for e in compacted_entries}
        indexed = list(conn.execute("SELECT * FROM entries WHERE path=?", (path.name,)))
        if (len(by_id) != len(before) or len(incoming) != len(compacted_entries)
                or not using_llama and set(incoming) != set(by_id)
                or any(r["id"] not in by_id or not entries_mod.compatible_entry(r, by_id[r["id"]])
                       for r in indexed)):
            return CompactResult(name, False, before_tokens, before_tokens, len(before_unique),
                                 len(before_unique), 1.0, "entry identity conflict")
        # Re-ingest this file's entries into FTS while still holding the same
        # file lock. A durable flag keeps a crash between rename and commit
        # eligible for re-indexing from the authoritative Markdown.
        if using_llama:
            conn.execute("UPDATE files SET needs_compact=1 WHERE path=?", (path.name,))
        replaced = False
        conn.execute("SAVEPOINT compact_file_fts")
        try:
            # Preserve evidence of allowed duplicate merges and earlier versions.
            if original != new_text:
                conn.execute("""CREATE TABLE IF NOT EXISTS compact_history(
                             path TEXT, digest TEXT, markdown TEXT, PRIMARY KEY(path,digest))""")
                import hashlib
                conn.execute("INSERT OR IGNORE INTO compact_history VALUES(?,?,?)",
                             (path.name, hashlib.sha256(original.encode()).hexdigest(), original))
            fts.delete_entries_for(conn, path.name)
            fts.upsert_file(
                conn,
                fts.FileRow(
                    path=path.name,
                    prefix=prefix,
                    description=str(compacted.metadata.get("description", "")),
                    tags=" ".join(compacted.metadata.get("tags", []) or []),
                    status=str(compacted.metadata.get("status", "active")),
                    entry_count=len(compacted_entries),
                    created=str(compacted.metadata.get("created", "")),
                    updated=str(compacted.metadata.get("updated", "")),
                    needs_compact=0,
                ),
            )
            for e in compacted_entries:
                fts.insert_entry(
                    conn,
                    id=e.id,
                    path=path.name,
                    prefix=prefix,
                    timestamp=e.timestamp,
                    tags=" ".join(e.tags),
                    content=entries_mod._strip_strike(e.body),
                    superseded=1 if e.superseded_by else 0,
                )
            files_mod.atomic_write_text(path, new_text)
            replaced = True
            conn.execute("RELEASE SAVEPOINT compact_file_fts")
        except BaseException:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT compact_file_fts")
                conn.execute("RELEASE SAVEPOINT compact_file_fts")
            finally:
                if replaced:
                    files_mod.atomic_write_text(path, original)
            raise

    logger.info(
        "compact accepted: %s  %d→%d tokens (%.1f%% preservation)",
        name, before_tokens, len(new_text) // 4, ratio * 100,
    )
    return CompactResult(
        name, True, before_tokens, len(new_text) // 4,
        len(before_unique), len(after_unique), ratio,
    )


def _compact_duplicates(cfg: Config, original: str) -> str:
    """Have the model nominate duplicate groups; keep authored text local and exact."""
    post = frontmatter.loads(original)
    source = files_mod._parse_entries(post.content)
    references = {e.superseded_by for e in source if e.superseded_by}
    if len({e.id for e in source}) != len(source):
        raise ValueError("memory entry IDs must be unique")
    eligible = defaultdict(list)
    for entry in source:
        if entry.id in references or entry.superseded_by or entries_mod._body_is_striked(entry.body):
            continue
        if not entry.tags or not entry.body.strip():
            continue
        try:
            day = datetime.fromisoformat(entry.timestamp).date()
        except ValueError:
            continue
        eligible[(day, entry.body)].append(entry)
    candidates = [group for group in eligible.values() if len(group) > 1]
    remove = set()
    merge_tags = {}

    def merge(members):
        first = min(members, key=lambda e: e.timestamp)
        remove.update(e.id for e in members if e.id != first.id)
        merge_tags[first.id] = list(dict.fromkeys(tag for member in members for tag in member.tags))

    def divide(group):
        if len(group) < 4:
            return None
        mid = len(group) // 2
        return group[:mid], group[mid:]

    def run(batch):
        choices = []
        for group in batch:
            body = group[0].body
            sample = body if len(body) <= 800 else body[:400] + "\n[…excerpt…]\n" + body[-400:]
            choices.append({
                "shared_body_example": sample,
                "entries": [{"id": e.id, "timestamp": e.timestamp, "tags": e.tags} for e in group],
            })
        messages = [
            {"role": "system", "content": (
                "Find genuine duplicate entries in this memory file. Each candidate contains entries "
                "with the exact same body and date. Propose a merge only for IDs from the same candidate "
                "whose tag sets share at least one tag. Return JSON {\"groups\":[[\"id1\",\"id2\"]]}. "
                "Groups must be disjoint. Include all eligible duplicates. Output an empty array if none qualify."
            )},
            {"role": "user", "content": json.dumps(choices, ensure_ascii=False)},
        ]
        response = llm_mod.call_llm(cfg, "compact", messages=messages, json_mode=True)
        value = json.loads(llm_mod.extract_text(response))
        groups = value.get("groups") if isinstance(value, dict) else None
        if not isinstance(groups, list):
            raise ValueError("compaction response has no groups array")
        seen = set()
        for group in groups:
            if (not isinstance(group, list) or len(group) < 2 or not all(isinstance(i, str) for i in group)
                    or len(group) != len(set(group)) or seen.intersection(group)):
                raise ValueError("compaction returned invalid entry groups")
            ids = set(group)
            members = next(([e for e in candidate if e.id in ids] for candidate in batch
                            if ids <= {e.id for e in candidate}), None)
            if members is None or not set.intersection(*(set(e.tags) for e in members)):
                raise ValueError("compaction proposed a merge outside the eligible duplicates")
            seen.update(group)
            merge(members)

        # An empty or partial proposal can miss an exact duplicate. Local
        # equality checks give the same guarantee for the remaining entries.
        for candidate in batch:
            remaining = [e for e in candidate if e.id not in seen]
            while remaining:
                anchor, *others = remaining
                members = max(([e for e in others if tag in e.tags] for tag in anchor.tags), key=len)
                if members:
                    merge([anchor, *members])
                remaining = [e for e in others if e.id not in remove and e.id not in merge_tags]

    if candidates:
        for _ in llama_cpp.batches(candidates, run, divide):
            pass
    matches = list(files_mod.ENTRY_HEADING_RE.finditer(post.content))
    parts = [post.content[:matches[0].start()]] if matches else [post.content]
    for i, (entry, match) in enumerate(zip(source, matches, strict=True)):
        if entry.id in remove:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(post.content)
        heading = entry.heading_line
        if entry.id in merge_tags:
            heading = files_mod.render_heading(timestamp=entry.timestamp, entry_id=entry.id, tags=merge_tags[entry.id])
        parts.extend((heading, post.content[match.end():end]))
    post.content = "".join(parts)
    post.metadata["entry_count"] = len(source) - len(remove)
    post.metadata["needs_compact"] = False
    if remove:
        post.metadata["updated"] = files_mod.today()
    return frontmatter.dumps(post) + "\n"


def _unwrap_code_fence(text: str) -> str:
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return text


def run_pending(cfg: Config, conn: sqlite3.Connection) -> list[CompactResult]:
    pending = fts.files_needing_compact(conn)
    results: list[CompactResult] = []
    for name in pending:
        results.append(compact_file(cfg, conn, name=name))
    return results


async def run_llama_tick(cfg: Config) -> None:
    """Process flagged files at a bounded rate outside the classifier loop."""
    def run_one() -> None:
        with fts.cursor() as conn:
            row = conn.execute("SELECT path FROM files WHERE needs_compact=1 ORDER BY updated, path LIMIT 1").fetchone()
            if row:
                result = compact_file(cfg, conn, name=row[0])
                logger.info("compact job accepted=%s ratio=%.3f", result.accepted, result.preservation_ratio)

    while True:
        await asyncio.sleep(300)
        try:
            await asyncio.to_thread(run_one)
        except Exception as exc:  # noqa: BLE001
            logger.warning("compact tick failed (%s)", type(exc).__name__)
