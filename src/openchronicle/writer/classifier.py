"""Classifier stage: event-daily → user-/project-/topic-/tool-/person-/org-.

Runs after the S2 reducer successfully appends a session summary to
``event-YYYY-MM-DD.md``. Reads that entry plus a small window of the
preceding entries of the same day, calls the ``classifier`` LLM stage,
and lets it drive the same tool-call loop the old routing stage used
(read_memory / search_memory / append / create / supersede / commit).

The prompt forbids writing back to ``event-*.md`` — event-daily is owned
by the reducer. The classifier's *only* job is to distill durable
facts into the non-event files.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import combinations
from typing import Any

from .. import content_privacy, privacy_scope
from ..config import Config
from ..logger import get
from ..prompts import load as load_prompt
from ..session import store as session_store
from ..store import entries as entries_mod
from ..store import files as files_mod
from ..store import fts
from . import classifier_budget, llama_cpp
from . import llm as llm_mod
from . import tools as tools_mod

logger = get("openchronicle.writer")

# How many trailing entries from yesterday's event-daily file to carry in as
# context. One day is deliberate: the classifier has retrieval tools
# (`search_memory` / `read_memory`) and should pull more on its own if a
# specific fact seems to need older grounding.
_PRIOR_DAY_ENTRIES = 8
_ENTRY_WRITES = {"append", "create", "supersede"}


@dataclass
class ClassifyResult:
    session_id: str
    committed: bool = False
    summary: str = ""
    written_ids: list[str] = field(default_factory=list)
    created_paths: list[str] = field(default_factory=list)
    iterations: int = 0
    skipped_reason: str = ""


@dataclass(frozen=True)
class _Source:
    section: str
    heading: str
    body: str


def classify_window(
    cfg: Config,
    *,
    session_id: str,
    event_daily_path: str,
    start: datetime,
    end: datetime,
    include_prior_day: bool = False,
    timeline_end: datetime | None = None,
) -> ClassifyResult:
    """Classify event-daily entries for ``session_id`` within ``[start, end)``.

    Used by two callers:
      * the 30-min classifier tick during an active session — classifies the
        window ``[classified_end or session_start, now)`` and advances
        ``classified_end`` on success.
      * the terminal classifier after session-end reduce — classifies the
        trailing window ``[classified_end or session_start, session_end)``.

    Only entries in event-daily tagged ``sid:<session_id>`` with a
    timestamp in the window count as focus entries; if none match the
    window, the tick is a silent no-op.
    """
    if not cfg.reducer.enabled:
        return ClassifyResult(session_id=session_id, skipped_reason="reducer disabled")

    with session_store.processing_lock(session_id), fts.cursor() as conn:
        entries_mod.write_preset_files(conn)
        using_llama = cfg.model_for("classifier").llama_cpp

        focus_entries = _focus_entries_in_range(
            event_daily_path=event_daily_path,
            session_id=session_id,
            # Entry headings are minute precision. Include the boundary
            # minute so a late reducer append in that minute stays eligible.
            start=start.replace(second=0, microsecond=0) if using_llama else start,
            end=end,
        )
        if not focus_entries:
            if _pending(conn, session_id):
                return ClassifyResult(session_id)
            return ClassifyResult(
                session_id=session_id,
                skipped_reason="no session entries in window",
            )

        prior_day_text = _render_prior_day(start) if include_prior_day else ""
        if using_llama:
            return _run_llama_batches(
                cfg, conn, session_id, event_daily_path, focus_entries,
                _timeline_sections(conn, start, timeline_end or end), prior_day_text,
            )

        context = _assemble_context(
            event_daily_path=event_daily_path,
            focus_entries=focus_entries,
            timeline_text=_render_timeline_blocks(conn, start, timeline_end or end),
            prior_day_text=prior_day_text,
        )

        return _run_tool_loop(
            cfg, conn,
            session_id=session_id,
            event_daily_path=event_daily_path,
            context=context,
        )


def classify_after_reduce(
    cfg: Config,
    *,
    session_id: str,
    event_daily_path: str,
    just_written_entry_id: str = "",
    session_start: datetime | None = None,
    session_end: datetime | None = None,
    window_start: datetime | None = None,
) -> ClassifyResult:
    """Terminal-reduce classifier entry point.

    If ``window_start`` is provided (e.g. ``classified_end`` from the
    sessions table), classify only the trailing window
    ``[window_start, session_end)`` — the 30-min tick has already handled
    everything earlier in the session. Otherwise fall back to the whole
    session (behaves like the legacy callsite).
    """
    if not cfg.reducer.enabled:
        return ClassifyResult(session_id=session_id, skipped_reason="reducer disabled")

    if session_start is None or session_end is None:
        # Legacy path: no time bounds available — best we can do is classify
        # every entry tagged with this session and hope for the best.
        return _classify_untimed(
            cfg,
            session_id=session_id,
            event_daily_path=event_daily_path,
            just_written_entry_id=just_written_entry_id,
        )

    effective_start = window_start or session_start
    # Event-daily entries are appended with wall-clock "now" timestamps
    # (not the session's nominal start/end), so the focus-entry filter
    # must end at the current moment — especially on the catch-up path
    # where the reducer runs long after session_end.
    now = datetime.now().astimezone()
    window_end = max(session_end, now)
    if effective_start >= window_end:
        return ClassifyResult(
            session_id=session_id,
            skipped_reason="terminal window empty (already classified)",
        )
    return classify_window(
        cfg,
        session_id=session_id,
        event_daily_path=event_daily_path,
        start=effective_start,
        end=window_end,
        include_prior_day=True,
        timeline_end=session_end,
    )


def _classify_untimed(
    cfg: Config,
    *,
    session_id: str,
    event_daily_path: str,
    just_written_entry_id: str,
) -> ClassifyResult:
    with session_store.processing_lock(session_id), fts.cursor() as conn:
        entries_mod.write_preset_files(conn)
        focus_entries = _focus_entries(
            event_daily_path=event_daily_path,
            session_id=session_id,
            fallback_entry_id=just_written_entry_id,
        )
        if not focus_entries:
            if _pending(conn, session_id):
                return ClassifyResult(session_id)
            return ClassifyResult(
                session_id=session_id,
                skipped_reason=f"no entries found in {event_daily_path}",
            )
        if cfg.model_for("classifier").llama_cpp:
            return _run_llama_batches(cfg, conn, session_id, event_daily_path, focus_entries, [], "")
        context = _assemble_context(
            event_daily_path=event_daily_path,
            focus_entries=focus_entries,
            timeline_text="",
            prior_day_text="",
        )
        return _run_tool_loop(
            cfg, conn,
            session_id=session_id,
            event_daily_path=event_daily_path,
            context=context,
        )


def _focus_entries_in_range(
    *, event_daily_path: str, session_id: str,
    start: datetime, end: datetime,
) -> list[files_mod.ParsedEntry]:
    path = files_mod.memory_path(event_daily_path)
    if not path.exists():
        return []
    try:
        parsed = files_mod.read_file(path)
    except Exception:  # noqa: BLE001
        return []
    sid_tag = f"sid:{session_id}"
    matches: list[files_mod.ParsedEntry] = []
    for e in parsed.entries:
        if sid_tag not in e.tags:
            continue
        ts = _parse_entry_ts(e.timestamp)
        if ts is None:
            # Timestamp unparseable — keep it so the classifier sees it
            # rather than silently dropping a tagged entry.
            matches.append(e)
            continue
        ts_cmp = _align_tz(ts, start)
        start_cmp = start
        end_cmp = end
        if start_cmp <= ts_cmp < end_cmp:
            matches.append(e)
    return matches


def _align_tz(ts: datetime, ref: datetime) -> datetime:
    """Make ``ts`` comparable with ``ref`` — if one is naive, make the other naive too."""
    if (ts.tzinfo is None) == (ref.tzinfo is None):
        return ts
    if ts.tzinfo is None and ref.tzinfo is not None:
        return ts.replace(tzinfo=ref.tzinfo)
    return ts.replace(tzinfo=None)


def _parse_entry_ts(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _focus_entries(
    *, event_daily_path: str, session_id: str, fallback_entry_id: str,
) -> list[files_mod.ParsedEntry]:
    """Return every entry in today's event-daily tagged with this session.

    Falls back to ``[fallback_entry_id]`` (the single last-written entry) if
    the session tag is missing — keeps behaviour sane even if the tag
    convention shifts.
    """
    path = files_mod.memory_path(event_daily_path)
    if not path.exists():
        return []
    try:
        parsed = files_mod.read_file(path)
    except Exception:  # noqa: BLE001
        return []
    sid_tag = f"sid:{session_id}"
    matches = [e for e in parsed.entries if sid_tag in e.tags]
    if matches:
        return matches
    for e in parsed.entries:
        if e.id == fallback_entry_id:
            return [e]
    return [parsed.entries[-1]] if parsed.entries else []


def _timeline_sections(
    conn: sqlite3.Connection, start: datetime, end: datetime,
) -> list[_Source]:
    rows = conn.execute(
        """
        SELECT start_time, end_time, entries, apps_used
          FROM timeline_blocks
         WHERE end_time > ? AND start_time < ?
         ORDER BY start_time ASC
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    out = []
    for r in rows:
        try:
            s = datetime.fromisoformat(r["start_time"]).strftime("%H:%M")
            e = datetime.fromisoformat(r["end_time"]).strftime("%H:%M")
        except (TypeError, ValueError):
            s, e = r["start_time"], r["end_time"]
        entries = json.loads(r["entries"] or "[]")
        header = f"[{s}-{e}]"
        if not entries:
            out.append(_Source("timeline", header + " (no notable activity)", ""))
        else:
            out.append(_Source("timeline", header, "\n".join(f"  - {entry}" for entry in entries)))
    return out


def _render_timeline_blocks(conn: sqlite3.Connection, start: datetime, end: datetime) -> str:
    sources = _timeline_sections(conn, start, end)
    return "\n".join(_render_source(s) for s in sources) or "(no timeline blocks recorded for this session)"


def _render_source(source: _Source) -> str:
    return f"{source.heading}\n{source.body}" if source.body else source.heading


def _render_prior_day(session_start: datetime) -> str:
    prior_date = (session_start - timedelta(days=1)).strftime("%Y-%m-%d")
    name = f"event-{prior_date}.md"
    path = files_mod.memory_path(name)
    if not path.exists():
        return ""
    try:
        parsed = files_mod.read_file(path)
    except Exception:  # noqa: BLE001
        return ""
    tail = parsed.entries[-_PRIOR_DAY_ENTRIES:]
    if not tail:
        return ""
    out: list[str] = [f"From {name} (last {len(tail)} entries):", ""]
    for e in tail:
        out.append(f"### [{e.timestamp}] {{id: {e.id}}}")
        body = e.body.strip()
        if body:
            out.append(body)
        out.append("")
    return "\n".join(out).strip()


def _assemble_context(
    *,
    event_daily_path: str,
    focus_entries: list[files_mod.ParsedEntry],
    timeline_text: str,
    prior_day_text: str,
) -> str:
    parts: list[str] = [f"Source file: {event_daily_path}", ""]
    parts.append("## Session entries (focus — classify these)")
    for e in focus_entries:
        parts.append(f"### [{e.timestamp}] {{id: {e.id}}}")
        body = e.body.strip()
        if body:
            parts.append(body)
        parts.append("")
    if timeline_text:
        parts.append("## Timeline blocks covering this session")
        parts.append(
            "These are the verbatim-preserving activity slices the reducer compressed. "
            "Use them to ground any durable fact you're considering writing — "
            "or to skip a fact that the compressed entry overstates."
        )
        parts.append("")
        parts.append(timeline_text)
        parts.append("")
    if prior_day_text:
        parts.append("## Preceding day (context, dedup anchor)")
        parts.append(prior_day_text)
        parts.append("")
    parts.append(
        "If you need earlier history or adjacent entity files, call "
        "`search_memory` or `read_memory` — don't guess."
    )
    return "\n".join(parts).strip()


def _render_index(conn: sqlite3.Connection) -> str:
    active = fts.list_files(conn, include_dormant=False, include_archived=False)
    if not active:
        return "(no non-event memory files yet — create them as needed)"
    # Classifier never touches event-*; show only the files it can
    # actually write to so it doesn't get tempted.
    filtered = [f for f in active if not f.path.startswith("event-")]
    if not filtered:
        return "(no non-event memory files yet — create them as needed)"
    lines = ["Active non-event memory files:"]
    for f in filtered[:30]:
        lines.append(
            f"- {f.path}  # {f.description}  "
            f"(tags: {f.tags}; entries: {f.entry_count}; updated: {f.updated})"
        )
    return "\n".join(lines)


def _run_llama_batches(
    cfg: Config, conn: sqlite3.Connection, session_id: str, event_daily_path: str,
    focus_entries: list[files_mod.ParsedEntry], timeline: list[_Source], prior_day: str,
) -> ClassifyResult:
    conn.execute("CREATE TABLE IF NOT EXISTS classifier_batches (digest TEXT PRIMARY KEY)")
    focus = [_Source("focus", f"### [{e.timestamp}] {{id: {e.id}}}", e.body.strip()) for e in focus_entries]
    scope = privacy_scope.load().revision if content_privacy.enabled(cfg) else "off"
    if len(prior_day.encode()) > 6_000:
        prior_day = "\n".join(line for line in prior_day.splitlines() if line.startswith("### ["))[:3_000]
        prior_day += "\nLook up the preceding day's bodies with the memory tools if needed."

    def divide(source: _Source):
        parts = llama_cpp.split_text(source.body) if len(source.body) > 256 else None
        if parts is None:
            return None
        return replace(source, body=parts[0]), replace(source, body=parts[1])

    def run(batch: list[_Source]) -> ClassifyResult:
        focus_text = "\n\n".join(_render_source(s) for s in batch if s.section == "focus")
        timeline_text = "\n\n".join(_render_source(s) for s in batch if s.section == "timeline")
        parts = [f"Source file: {event_daily_path}", "## Session entries (focus — classify these)"]
        parts.append(focus_text or "This part contains timeline excerpts. Use them as the primary evidence for this part.")
        if timeline_text:
            parts.extend(["## Timeline blocks covering this session", timeline_text])
        if prior_day:
            parts.extend(["## Preceding day (context, dedup anchor)", prior_day])
        parts.append("Use search_memory or read_memory for other context and to check for duplicate facts.")
        context = "\n\n".join(parts)
        evidence = json.dumps([scope, session_id, event_daily_path, focus_text, timeline_text], ensure_ascii=False)
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        if conn.execute("SELECT 1 FROM classifier_batches WHERE digest=?", (digest,)).fetchone():
            return ClassifyResult(session_id, committed=True)
        result = _run_tool_loop(cfg, conn, session_id=session_id, event_daily_path=event_daily_path, context=context)
        if result.committed and not _pending(conn, session_id):
            conn.execute("INSERT OR IGNORE INTO classifier_batches VALUES (?)", (digest,))
        return result

    result = ClassifyResult(session_id)
    summaries = []
    for batch_result in llama_cpp.batches(focus + timeline, run, divide):
        result.written_ids.extend(batch_result.written_ids)
        result.created_paths.extend(batch_result.created_paths)
        result.iterations += batch_result.iterations
        if not batch_result.committed:
            return result
        if batch_result.summary:
            summaries.append(batch_result.summary)
    # Re-splitting or a changed time window may change batch identities.
    # No aggregate success while an older write for this session is missing.
    result.committed = not _pending(conn, session_id)
    result.summary = "\n".join(summaries)
    return result


def _pending(conn: sqlite3.Connection, session_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM classifier_pending_writes WHERE session_id=? LIMIT 1", (session_id,),
    ).fetchone() is not None


def _write_keys(name: str, args: dict[str, Any]) -> list[str]:
    """Most specific intent first, then possible earlier incomplete calls.

    An append and a create with the same path and body achieve the same
    write. For incomplete calls require the same tool and every known field.
    A replacement also needs to match the original entry.
    """
    def text(key: str) -> str:
        value = args.get(key)
        return value if isinstance(value, str) else ""

    path = text("path")
    try:
        files_mod.validate_prefix(path)
        path = files_mod.memory_path(path).name
    except ValueError:
        path = ""
    replacement = name == "supersede"
    fields = {"path": path, "body": text("new_content" if replacement else "content").strip()}
    if replacement:
        fields["old"] = text("old_entry_id")
    known = [(k, v) for k, v in fields.items() if v]
    keys = []
    for count in range(len(known), -1, -1):
        for subset in combinations(known, count):
            kind = "entry" if not replacement and count == 2 else name
            encoded = json.dumps([kind, subset])
            keys.append(hashlib.sha256(encoded.encode()).hexdigest())
    return keys


class _PendingWrites:
    """Persist only fingerprints of unresolved calls, never their arguments."""

    def __init__(self, conn: sqlite3.Connection, session_id: str, context: str):
        self.conn = conn
        self.sid = session_id
        self.batch = hashlib.sha256(context.encode()).hexdigest()
        self.operations = dict(conn.execute(
            "SELECT operation, batch FROM classifier_pending_writes WHERE session_id=?", (session_id,),
        ))

    def blocks_commit(self, batched: bool) -> bool:
        # Other split batches must still run to reach the one needing repair.
        # The caller independently gates the whole session and its receipts.
        return self.batch in self.operations.values() if batched else bool(self.operations)

    def begin(
        self, name: str, args: dict[str, Any], original: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        candidates = _write_keys(name, args)
        if original is not None and args != original:
            # A previous attempt may have failed before resolving its local
            # handles. Prefer an exact match in either representation.
            raw = _write_keys(name, original)
            candidates = [candidates[0], raw[0], *candidates[1:], *raw[1:]]
        key = candidates[0]
        # Choose at most one previous failure, BEFORE adding this attempt.
        # A fully specified failure takes precedence over a partial one.
        repair = next((k for k in candidates if k in self.operations), key)
        # Autocommit before dispatch. An interruption after writing the file
        # must still require confirmation from the store on the next retry.
        self.conn.execute(
            "INSERT INTO classifier_pending_writes(session_id,batch,operation) VALUES(?,?,?) "
            "ON CONFLICT(session_id,operation) DO UPDATE SET batch=excluded.batch",
            (self.sid, self.batch, key),
        )
        self.operations[key] = self.batch
        return key, repair

    def confirm(self, keys: tuple[str, str]) -> None:
        self.conn.execute(
            "DELETE FROM classifier_pending_writes WHERE session_id=? AND operation IN (?,?)",
            (self.sid, *keys),
        )
        for key in keys:
            self.operations.pop(key, None)


def _run_tool_loop(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    session_id: str,
    event_daily_path: str,
    context: str,
) -> ClassifyResult:
    with llama_cpp.classifier_http_scope(cfg.model_for("classifier")):
        return _run_tool_loop_inner(
            cfg,
            conn,
            session_id=session_id,
            event_daily_path=event_daily_path,
            context=context,
        )


def _run_tool_loop_inner(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    session_id: str,
    event_daily_path: str,
    context: str,
) -> ClassifyResult:
    system = load_prompt("classifier.md", language=cfg.writer.output_language)
    schema = load_prompt("schema.md", language=cfg.writer.output_language)
    index = _render_index(conn)

    user_msg = (
        f"# Schema\n\n{schema}\n\n"
        f"# Memory index\n\n{index}\n\n"
        f"# Event-daily context\n\n{context}\n\n"
        f"Source file (do NOT write to it): {event_daily_path}\n"
        f"Session being classified: {session_id}"
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_msg},
    ]

    state = tools_mod.CommitState()
    max_iter = cfg.writer.max_tool_iterations
    model = cfg.model_for("classifier")
    using_llama = model.llama_cpp
    budget = None if using_llama else classifier_budget.load(cfg.classifier)
    bounded = budget is not None or using_llama
    pending = _PendingWrites(conn, session_id, context)
    if pending.operations:
        messages[-1]["content"] += (
            "\nAn earlier write failed. Retry the outstanding writes for this evidence "
            "before committing. Identical active entries are safely deduplicated."
        )
    log_session = session_id if re.fullmatch(r"sess_[a-f0-9]{12}", session_id) else "unrecognized"

    for iteration in range(max_iter):
        schemas = tools_mod.CLASSIFIER_TOOL_SCHEMAS
        allowed_tools = tools_mod.TOOL_NAMES
        call_messages = messages
        call_options: dict[str, Any] = {}
        remaining = max_iter - iteration
        if using_llama:
            call_options["tool_choice"] = "required"
            if iteration == 0:
                call_options["reserve_tokens"] = min(14_336, 2_048 + max(0, max_iter - 1) * (model.max_tokens or 0))
        if bounded and max_iter >= 3 and remaining <= 3:
            if remaining == 1:
                if pending.blocks_commit(using_llama):
                    logger.info("classifier %s: final commit deferred after a failed write", session_id)
                    break
                allowed_tools = {"commit"}
                call_options["tool_choice"] = {"type": "function", "function": {"name": "commit"}}
                note = (
                    "本轮调用 commit 结束分类。summary 只总结此前成功写入的内容。"
                    "如果没有新增记忆，summary 使用空字符串。"
                )
            elif remaining == 2:
                allowed_tools = tools_mod.TOOL_NAMES - classifier_budget.READ_TOOLS
                call_options["tool_choice"] = "required"
                note = (
                    "本轮禁止调用 read_memory 或 search_memory。"
                    if using_llama
                    else ""
                ) + (
                    "本轮是最后一次写入机会。用 create 同时建立新文件并写入首条记忆，"
                    "或用 append 写入已有文件。如果无需写入，调用 commit。"
                )
            else:
                note = "本次分类还剩三轮。最多再查重一次，随后完成已确认的写入，最后调用 commit。"
            if using_llama:
                # Keep system prompt and tool schemas frozen so local KV prefix cache stays hot
                # across the final 3 rounds (dispatch still enforces allowed_tools; remaining==1
                # forces commit via tool_choice, which Strata appends at the prompt tail).
                if messages[-1]["role"] == "user":
                    messages[-1] = {**messages[-1], "content": messages[-1]["content"] + "\n\n" + note}
                else:
                    messages.append({"role": "user", "content": note})
                call_messages = messages
            else:
                schemas = [s for s in schemas if s["function"]["name"] in allowed_tools]
                call_messages = [{**messages[0], "content": system + "\n\n" + note}, *messages[1:]]
        try:
            try:
                resp = llm_mod.call_llm(cfg, "classifier", messages=call_messages, tools=schemas, **call_options)
            except llama_cpp.InputTooLong:
                if iteration == 0:
                    raise
                compacted = classifier_budget.llama_read_receipts(call_messages)
                resp = llm_mod.call_llm(cfg, "classifier", messages=compacted, tools=schemas, **call_options)
        except llama_cpp.ContextLimit as exc:
            if using_llama and iteration == 0:
                raise
            logger.warning("classifier %s: incomplete tool history (%s)", log_session, type(exc).__name__)
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "classifier %s: LLM call failed at iter %d: %s",
                session_id, iteration, exc,
            )
            break

        tool_calls = llm_mod.extract_tool_calls(resp)
        text = llm_mod.extract_text(resp)
        if remaining <= 3 or not tool_calls:
            choices = getattr(resp, "choices", None)
            finish = getattr(choices[0], "finish_reason", None) if choices else None
            if finish not in ("tool_calls", "stop", "length", "content_filter", "function_call"):
                finish = "other"
            names = [
                name if isinstance(name, str) and name in tools_mod.TOOL_NAMES else "unknown"
                for name in (call["name"] for call in tool_calls[:8])
            ]
            logger.info(
                "classifier %s: round=%d finish=%s tools=%s calls=%d",
                session_id, iteration + 1, finish, ",".join(names) or "none", len(tool_calls),
            )

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": text or None}
        if tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": c["id"] or f"call_{iteration}_{i}",
                    "type": "function",
                    "function": {
                        "name": c["name"],
                        "arguments": json.dumps(c["arguments"], ensure_ascii=False),
                    },
                }
                for i, c in enumerate(tool_calls)
            ]
        messages.append(assistant_msg)

        if not tool_calls:
            logger.info("classifier %s: ended without commit at iter %d", session_id, iteration)
            break

        for i, call in enumerate(tool_calls):
            name = call["name"]
            args = call["arguments"] if isinstance(call["arguments"], dict) else {}
            original = args
            try:
                # Resolve only an existing local file handle. Never restore entity
                # values in generated bodies or return the vault to the model.
                if isinstance(args.get("path"), str):
                    resolved = content_privacy.resolve_memory_path(args["path"])
                    try:
                        exists = files_mod.memory_path(resolved).exists()
                    except ValueError:
                        exists = False
                    if exists:
                        args = {**args, "path": resolved}
                if isinstance(args.get("old_entry_id"), str):
                    args = {**args, "old_entry_id": content_privacy.restore_handles(args["old_entry_id"])}
            except Exception as exc:
                if name in _ENTRY_WRITES and not str(original.get("path") or "").startswith("event-"):
                    pending.begin(name, original)
                    _log_write_error(log_session, iteration + 1, name, tools_mod.write_exception(exc))
                raise

            forbidden = str(args.get("path") or "").startswith("event-")
            keys = None
            if name in _ENTRY_WRITES and not forbidden:
                keys = pending.begin(name, args, original)
            if (name in _ENTRY_WRITES or name == "flag_compact") and forbidden:
                result = tools_mod.write_error(tools_mod.WriteError.FORBIDDEN_EVENT_FILE)
            elif name not in tools_mod.TOOL_NAMES:
                result = {"error": f"unknown tool: {name}"}
            elif name not in allowed_tools:
                result = tools_mod.write_error(tools_mod.WriteError.UNAVAILABLE_IN_ROUND)
            elif name in _ENTRY_WRITES and not args:
                result = tools_mod.write_error(tools_mod.WriteError.INVALID_ARGUMENTS)
            elif name == "commit" and pending.blocks_commit(using_llama):
                result = {"error": "fix the failed write before committing"}
            else:
                try:
                    if bounded and name in classifier_budget.READ_TOOLS:
                        args = classifier_budget.bound_lookup(name, args)
                    result = tools_mod.dispatch(
                        name, args, conn=conn,
                        soft_limit_tokens=cfg.writer.soft_limit_tokens,
                        state=state,
                        require_initial_entry=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    if name in _ENTRY_WRITES:
                        result = tools_mod.write_exception(exc)
                    else:
                        result = {"error": f"tool crashed: {exc}"}
                        logger.exception("classifier tool %s failed", name)
                if name in classifier_budget.READ_TOOLS:
                    if using_llama:
                        result = classifier_budget.bound_llama_result(result, len(tool_calls))
                    elif budget is not None:
                        result = budget.bound_result(result, len(tool_calls))
            if name in _ENTRY_WRITES and "error" in result:
                _log_write_error(log_session, iteration + 1, name, result)
                if name == "create" and result.get("error_code") == tools_mod.WriteError.FILE_EXISTS:
                    result["hint"] = (
                        "Check that this is the intended file. If so, use append with the same path "
                        "and identical content. A paraphrase cannot confirm the failed write."
                    )
            if keys is not None:
                entry_id = result.get("new_id" if name == "supersede" else "id")
                if result.get("ok") and "error" not in result and entry_id:
                    pending.confirm(keys)
                else:
                    # A commit earlier in this response cannot cover a later failure.
                    state.committed = False
                    state.summary = ""
            messages.append(_tool_response(assistant_msg, i, name, result))

        if state.committed:
            logger.info(
                "classifier %s: commit executed round=%d entries=%d",
                session_id, iteration + 1, len(state.written_ids),
            )
            return ClassifyResult(
                session_id=session_id,
                committed=True,
                summary=state.summary,
                written_ids=list(state.written_ids),
                created_paths=list(state.created_paths),
                iterations=iteration + 1,
            )

    return ClassifyResult(
        session_id=session_id,
        committed=state.committed,
        summary=state.summary,
        written_ids=list(state.written_ids),
        created_paths=list(state.created_paths),
        iterations=max_iter,
    )


def _log_write_error(session_id: str, round_number: int, name: str, result: dict[str, Any]) -> None:
    try:
        category = tools_mod.WriteError(result.get("error_code"))
    except (TypeError, ValueError):
        category = tools_mod.WriteError.UNEXPECTED_ERROR
    logger.warning(
        "classifier %s: write failed round=%d tool=%s category=%s",
        session_id, round_number, name, category,
    )


def _tool_response(
    assistant_msg: dict[str, Any], i: int, name: str, result: dict[str, Any]
) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": assistant_msg["tool_calls"][i]["id"],
        "name": name,
        "content": json.dumps(result, ensure_ascii=False),
    }
