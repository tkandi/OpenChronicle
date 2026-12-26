"""Build one TimelineBlock from a short (default 1-minute) window of captures.

Reads capture-buffer JSON files whose ``timestamp`` falls inside the
window, renders them into a prompt, and asks the LLM to produce a
small list of self-contained ``[App] …`` lines. Idempotent: skips
windows that already have a block.

The prompt reads the structured S1 fields (``focused_element``,
``visible_text``, ``url``) written by ``capture/s1_parser.py`` rather
than re-rendering the raw AX tree. Pre-v2 captures without those
fields are back-rendered via ``ax_tree_to_markdown`` as a fallback.
"""

from __future__ import annotations

import json
from bisect import bisect_left
from datetime import datetime
from pathlib import Path
from threading import Event

from .. import content_privacy, paths
from ..capture import catalog, library
from ..capture.ax_models import ax_tree_to_markdown
from ..config import Config
from ..logger import get
from ..prompts import load as load_prompt
from ..writer import llama_cpp
from ..writer import llm as llm_mod
from . import store

logger = get("openchronicle.timeline")

# Per-capture slice that goes into the timeline prompt. S1 parser
# already caps visible_text at 10k; the timeline prompt is now a
# verbatim-preserving normalizer, so we want to keep as much as the
# context budget allows. 1-min windows rarely carry more than ~6
# captures in practice.
_PER_CAPTURE_TEXT_LIMIT = 4000
# Defensive ceiling: if something goes haywire and a 1-min window has
# 30+ captures, keep the newest ones. Later events are more recent and
# tend to be more informative.
_MAX_EVENTS_PER_WINDOW = 30


def _capture_stem_in_window(stem: str, start: datetime, end: datetime) -> bool:
    """Parse the filename stem back to a datetime and check window membership."""
    ts = _stem_to_dt(stem)
    if ts is None:
        return False
    return start <= ts < end


def _stem_to_dt(stem: str) -> datetime | None:
    # Capture filenames look like ``2026-04-21T17-07-32p08-00`` or
    # ``…m05-00`` for negative offsets. Reverse the sanitisation that
    # scheduler.py applied so fromisoformat can parse it.
    if "~" in stem:
        import re
        stem, token = stem.rsplit("~", 1)
        if not re.fullmatch("[a-f0-9]{64}", token):
            return None
    if (len(stem) < 20 or stem[10] != "T" or "/" in stem or "\\" in stem
            or stem[13] != "-" or stem[16] != "-"):
        return None
    try:
        date_part = stem[:10]
        time_part = stem[11:19].replace("-", ":")
        offset = stem[19:]
        fraction = ""
        if offset.startswith("."):
            import re
            match = re.match(r"\.\d+", offset)
            if match is None:
                return None
            fraction = match[0]
            offset = offset[len(fraction):]
        if offset.startswith("p"):
            tz = "+" + offset[1:].replace("-", ":")
        elif offset.startswith(("m", "-")):
            tz = "-" + offset[1:].replace("-", ":")
        elif offset == "Z":
            tz = "+00:00"
        else:
            return None
        iso = f"{date_part}T{time_part}{fraction}{tz}"
        return datetime.fromisoformat(iso)
    except (ValueError, IndexError):
        return None


class CaptureIndex:
    """One directory snapshot per tick, queried in timestamp order."""

    def __init__(self, conn=None) -> None:
        self.conn = conn
        self._refresh()

    def _refresh(self) -> None:
        buf = paths.capture_buffer_dir()
        if buf.is_symlink():
            raise ValueError("unsafe capture buffer")
        self.change = buf.stat().st_mtime_ns if buf.exists() else None
        self.generation = getattr(library.reader(), "revision", None)
        ids = library.directory()
        if self.conn is not None:
            # A missing original must not turn a nonempty window into an empty one.
            ids.update(row[0] for row in self.conn.execute("SELECT id FROM captures"))
        if self.change is not None:
            ids.update(p.stem for p in buf.iterdir() if p.suffix == ".json" and p.is_file())
        records = sorted((stamp, buf / (stem + ".json")) for stem in ids
                         if (stamp := _stem_to_dt(stem)) is not None)
        self.times = [stamp for stamp, _ in records]
        self.files = [p for _, p in records]

    def between(self, start: datetime, end: datetime) -> list[Path]:
        buf = paths.capture_buffer_dir()
        if (self.change != (buf.stat().st_mtime_ns if buf.exists() else None)
                or self.generation != getattr(library.reader(), "revision", None)):
            self._refresh()
        return self.files[bisect_left(self.times, start):bisect_left(self.times, end)]


def captures_in_window(start: datetime, end: datetime) -> list[Path]:
    return CaptureIndex().between(start, end)


def _load_captures(capture_files: list[Path]) -> list[tuple[Path, dict]]:
    """A partial read must not produce a successful block or advance the cursor."""
    parsed = []
    for p in capture_files:
        try:
            if p.parent == paths.capture_buffer_dir():
                data = catalog.read(p)
            else:
                data = json.loads(p.read_bytes())
                if not isinstance(data, dict):
                    raise ValueError("invalid source")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("timeline input unavailable or invalid") from None
        parsed.append((p, data))
    return parsed


def _format_events(
    parsed: list[tuple[Path, dict]], *, full: bool = False, first_number: int = 1,
) -> tuple[str, list[str]]:
    """Render captures for the timeline prompt. Returns (events_text, apps_used).

    Reads the structured S1 fields written by ``capture/s1_parser.py`` —
    ``focused_element``, ``visible_text``, ``url`` — and lays them out in
    the one-line-per-capture format matching Einsia's S1 prompt rendering.
    Pre-v2 captures without those fields fall back to a bounded
    ``ax_tree_to_markdown`` render so historical buffer contents still work.
    """
    lines: list[str] = []
    apps: set[str] = set()

    files = parsed if full else parsed[-_MAX_EVENTS_PER_WINDOW:]
    for i, (p, data) in enumerate(files, first_number):
        ts_raw = str(data.get("timestamp", p.stem))
        ts = _short_time(ts_raw)

        wm = data.get("window_meta") or {}
        app = str(wm.get("app_name") or "Unknown")
        title = str(wm.get("title") or "")
        bundle = str(wm.get("bundle_id") or "")
        if app:
            apps.add(app)

        trigger = data.get("trigger") or {}
        event_type = str(trigger.get("event_type") or "")

        parts = [f"{i}. [{ts}] {app}"]
        if title:
            parts.append(f"— {title}")
        if bundle:
            parts.append(f"({bundle})")

        url = data.get("url")
        if url:
            parts.append(f"(URL: {url})")

        fe = data.get("focused_element") or {}
        role = str(fe.get("role") or "")
        if role:
            role_desc = f"[{role}]"
            if fe.get("is_editable"):
                role_desc += " (editing)"
            fe_title = str(fe.get("title") or "")
            if fe_title:
                role_desc += f" title={fe_title[:80]}"
            value_length = int(fe.get("value_length") or 0)
            if value_length:
                role_desc += f" len={value_length}"
            value = str(fe.get("value") or "")
            if value:
                role_desc += f": {value}"
            parts.append(role_desc)

        if event_type:
            parts.append(f"<{event_type}>")

        lines.append(" ".join(parts))

        visible_text = data.get("visible_text")
        if visible_text is None:
            # Pre-v2 capture — fall back to rendering the raw AX tree.
            ax = data.get("ax_tree")
            visible_text = ax_tree_to_markdown(ax) if ax else ""
        visible_text = str(visible_text).strip()
        if visible_text:
            if not full and len(visible_text) > _PER_CAPTURE_TEXT_LIMIT:
                visible_text = visible_text[:_PER_CAPTURE_TEXT_LIMIT] + "\n…(truncated)"
            preview = visible_text.replace("\n", " ")
            lines.append(f"| {preview}")

        lines.append("")
    return "\n".join(lines).strip(), sorted(apps)


def _short_time(ts: str) -> str:
    """`2026-04-21T17:07:32+08:00` → `17:07:32`. Best-effort only."""
    try:
        dt = datetime.fromisoformat(ts)
        return dt.strftime("%H:%M:%S")
    except ValueError:
        return ts[:19]


def _format_window(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def _timeline_entries(cfg: Config, prompt: str) -> list[str]:
    response = llm_mod.call_llm(cfg, "timeline", messages=[{"role": "user", "content": prompt}], json_mode=True)
    text = llm_mod.extract_text(response).strip()
    data = json.loads(text) if text else {}
    raw = data.get("entries") if isinstance(data, dict) else None
    return [str(e).strip() for e in raw if str(e).strip()] if isinstance(raw, list) else []


def _llama_entries(
    cfg: Config, parsed: list[tuple[Path, dict]], start: datetime, end: datetime, stopping: Event | None,
):
    template = load_prompt("timeline_block.md", language=cfg.writer.output_language)
    sources = []
    apps = set()
    for number, (path, capture) in enumerate(parsed, 1):
        event, names = _format_events([(path, capture)], full=True, first_number=number)
        apps.update(names)
        label = f"{number}. [{_short_time(str(capture.get('timestamp', path.stem)))}] {names[0]}"
        sources.append((number, names[0], label, event))

    def divide(source):
        number, app, label, event = source
        parts = llama_cpp.split_text(event) if len(event) > 256 else None
        if parts is None:
            return None
        return (number, app, label, parts[0]), (number, app, label, parts[1])

    def run(batch):
        if stopping is not None and stopping.is_set():
            raise llama_cpp.RouteError("timeline shutdown requested")
        # A reference is scoped to this request. On a split, each child
        # renders its own first occurrence, including the full text.
        first_seen = {}
        rendered = []
        for number, app, label, event in batch:
            if not event.startswith(label):
                rendered.append(f"{label} (continued)\n{event}")
                continue
            key = (app, event[len(label):])
            original = first_seen.get(key)
            if original is None:
                first_seen[key] = number
                rendered.append(event)
            else:
                rendered.append(f"{label} (content identical to snapshot {original})")
        events = "\n\n".join(rendered)
        prompt = template.format(start_time=_format_window(start), end_time=_format_window(end),
                                 capture_count=len(batch), events_text=events)
        result = _timeline_entries(cfg, prompt)
        if not result:
            raise llama_cpp.RouteError("timeline returned no records for a nonempty capture batch")
        return result

    entries = list(dict.fromkeys(item for group in llama_cpp.batches(sources, run, divide) for item in group))
    entries.extend(_missing_evidence(parsed, entries))
    return entries, sorted(apps)


def _missing_evidence(parsed: list[tuple[Path, dict]], entries: list[str]) -> list[str]:
    """Keep the original association of important capture fields if the model omits them."""
    evidence = []
    for path, data in parsed:
        window = data.get("window_meta") or {}
        app = str(window.get("app_name") or "Unknown")
        title = str(window.get("title") or "")
        url = str(data.get("url") or "")
        focus = data.get("focused_element") or {}
        authored = str(focus.get("value") or "") if focus.get("is_editable") else ""
        if len(authored) > 1_500:
            authored = authored[:1_500] + "…(truncated)"
        same_window = "\n".join(e for e in entries + evidence
                                if e.startswith(f"[{app}]") and (not title or title in e))
        if same_window and all(not value or value in same_window for value in (url, authored)):
            continue
        timestamp = _short_time(str(data.get("timestamp", path.stem)))
        location = f" {title}" if title else ""
        details = [f"原始快照 {timestamp}"]
        if url:
            details.append(f"URL {url}")
        if authored:
            details.append(f"输入框原文：{authored}")
        evidence.append(f"[{app}]{location}: " + "；".join(details))
    return evidence


def produce_block_for_window(
    cfg: Config,
    conn,
    *,
    start: datetime,
    end: datetime,
    capture_index: CaptureIndex | None = None,
    stopping: Event | None = None,
) -> store.TimelineBlock | None:
    """Build one block. Returns ``None`` if the window is empty or already done."""
    if content_privacy.enabled(cfg):
        from .. import privacy_pending
        privacy_pending.assert_ready_before(end)
    if store.has_window(conn, start, end):
        logger.debug(
            "timeline: window %s → %s already has a block", start.isoformat(), end.isoformat()
        )
        return None

    capture_files = (capture_index.between(start, end) if capture_index is not None
                     else CaptureIndex(conn).between(start, end))
    if not capture_files:
        logger.debug(
            "timeline: window %s → %s has 0 captures, skipping",
            start.isoformat(), end.isoformat(),
        )
        return None

    # Parse capture JSON once; reused for prompt rendering AND the heuristic
    # fallback so an LLM miss doesn't trigger a second pass over the same files.
    parsed = _load_captures(capture_files)
    if content_privacy.enabled(cfg):
        parsed = [(p, content_privacy.sanitize_capture(data, cfg)) for p, data in parsed]
    capture_count = len(parsed)
    if cfg.model_for("timeline").llama_cpp:
        if not parsed:
            return None
        entries, apps_used = _llama_entries(cfg, parsed, start, end, stopping)
    else:
        events_text, apps_used = _format_events(parsed)
        prompt = load_prompt("timeline_block.md", language=cfg.writer.output_language).format(
            start_time=_format_window(start), end_time=_format_window(end),
            capture_count=capture_count, events_text=events_text,
        )
        entries = []
        try:
            entries = _timeline_entries(cfg, prompt)
        except content_privacy.PrivacyBlocked:
            # Do not commit a fallback block or advance the cleanup watermark.
            raise
        except json.JSONDecodeError as exc:
            logger.warning("timeline: malformed JSON from LLM: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("timeline: LLM call failed: %s", exc)
        if not entries:
            entries = _heuristic_entries(parsed)

    block = store.TimelineBlock(
        start_time=start,
        end_time=end,
        timezone=start.tzname() or "",
        entries=entries,
        apps_used=apps_used,
        capture_count=capture_count,
    )
    if content_privacy.enabled(cfg):
        privacy_pending.assert_ready_before(end)
    store.insert(conn, block)
    logger.info(
        "timeline: stored block %s — %s → %s (%d entries, %d captures, apps=%s)",
        block.id, start.isoformat(), end.isoformat(),
        len(entries), capture_count, ", ".join(apps_used),
    )
    return block


def _heuristic_entries(parsed: list[tuple[Path, dict]]) -> list[str]:
    """Cheap fallback when the LLM returns no parseable entries."""
    groups: list[tuple[str, str, int]] = []
    for _p, data in parsed:
        wm = data.get("window_meta") or {}
        app = str(wm.get("app_name") or "Unknown")
        title = str(wm.get("title") or "")
        if groups and groups[-1][0] == app and groups[-1][1] == title:
            groups[-1] = (app, title, groups[-1][2] + 1)
        else:
            groups.append((app, title, 1))

    entries: list[str] = []
    for app, title, _count in groups:
        if title:
            entries.append(f"[{app}] worked in window '{title}', involving —")
        else:
            entries.append(f"[{app}] active, involving —")
    return entries
