"""Read-side helper for ``read_recent_capture``.

Reads capture originals by logical identity across the buffer and local archive and
returns the closest match to an optional timestamp with optional app / title
filters. Filenames are ISO timestamps (``:`` → ``-``, ``+`` → ``p``,
``-`` → ``m`` in the offset), which is enough to pre-filter by name before
opening the JSON — critical because each JSON is ~160 KB.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import content_privacy, paths
from ..store import fts as fts_store
from ..capture import library


def _parse_stem(stem: str) -> datetime | None:
    """Invert ``scheduler._safe_filename``. Returns None on malformed input."""
    from ..timeline.aggregator import _stem_to_dt
    return _stem_to_dt(stem)


def _parse_at(text: str) -> datetime:
    """Accept ISO timestamps or bare ``HH:MM[:SS]``. Bare times use today (local)."""
    s = text.strip()
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        now = datetime.now().astimezone()
        today = now.date()
        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                t = datetime.strptime(s, fmt).time()
                return datetime.combine(today, t, tzinfo=now.tzinfo)
            except ValueError:
                continue
        raise ValueError(f"cannot parse time: {text!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def _matches(
    data: dict[str, Any],
    app_name: str | None,
    window_title_substring: str | None,
) -> bool:
    if app_name is None and window_title_substring is None:
        return True
    meta = data.get("window_meta") or {}
    name = (meta.get("app_name") or "").lower()
    title = (meta.get("title") or "").lower()
    if app_name is not None and not content_privacy.matches_lookup(name, app_name):
        return False
    return not (
        window_title_substring is not None
        and not content_privacy.matches_lookup(title, window_title_substring)
    )


def _load_capture(path: Path) -> dict[str, Any] | None:
    try:
        from ..capture.catalog import read
        return read(path)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _format_response(
    path: Path, data: dict[str, Any], include_screenshot: bool
) -> dict[str, Any]:
    meta = data.get("window_meta") or {}
    focused = data.get("focused_element") or {}
    shot = data["screenshot"] if isinstance(data.get("screenshot"), dict) else {}
    shots = data.get("screenshots") if isinstance(data.get("screenshots"), list) else []
    stripped = bool(data.get("screenshot_stripped"))
    if stripped:
        shot, shots = {}, []
    available = bool(shot.get("image_base64") or any(
        isinstance(item, dict) and item.get("image_base64") for item in shots))
    out: dict[str, Any] = {
        "file_stem": path.stem, "availability": "stripped" if stripped else "available",
        "source": "buffer" if path.is_file() and not library.prefers_volume(path.stem) else "archive",
        "screenshot_available": available,
        "timestamp": data.get("timestamp"),
        "file": path.name,
        "app_name": meta.get("app_name"),
        "bundle_id": meta.get("bundle_id"),
        "window_title": meta.get("title"),
        "url": data.get("url"),
        "focused_element": {
            "role": focused.get("role") or "",
            "title": focused.get("title") or "",
            "value": focused.get("value") or "",
            "is_editable": bool(focused.get("is_editable")),
            "value_length": int(focused.get("value_length") or 0),
        },
        "visible_text": data.get("visible_text") or "",
        "screenshot_stripped": bool(data.get("screenshot_stripped")),
    }
    if include_screenshot and shot.get("image_base64"):
        out["screenshot_b64"] = shot["image_base64"]
        out["screenshot_mime"] = shot.get("mime_type") or "image/jpeg"
    if include_screenshot and shots:
        out["screenshots"] = [
            {
                "image_base64": item.get("image_base64") or "",
                "mime_type": item.get("mime_type") or "image/jpeg",
                "width": int(item.get("width") or 0),
                "height": int(item.get("height") or 0),
                "monitor": item.get("monitor") or {},
            }
            for item in shots
            if isinstance(item, dict) and item.get("image_base64")
        ]
    return out


def _exact_spelling(path):
    # An APFS lookup can succeed with a different case. Ask the descriptor for
    # its actual name rather than enumerating every historical capture.
    import os
    import sys
    if sys.platform == "darwin":
        import fcntl
        with path.open("rb") as stream:
            name = fcntl.fcntl(stream.fileno(), fcntl.F_GETPATH, bytes(1024))
        return os.path.basename(os.fsdecode(name.split(b"\0", 1)[0])) == path.name
    return any(item.name == path.name for item in path.parent.iterdir())


def _exact(stem, app_name, window_title_substring, include_screenshot):
    from ..capture import catalog
    from ..session.store import processing_lock

    with processing_lock("capture retention"), fts_store.cursor() as conn:
        row = conn.execute("SELECT * FROM captures WHERE id=?", (stem,)).fetchone()
        try:
            path = catalog.locate(stem)
            if path.exists() and not _exact_spelling(path):
                return None  # case-insensitive volume, not the requested id
            data = catalog.read(path)
            if row and row["timestamp"] != data["timestamp"]:
                raise ValueError("identity conflict")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if not row:
                return None
            status = "index_only" if isinstance(exc, FileNotFoundError) else "unverified"
            if isinstance(exc, library.Unavailable):
                status = "archive_unavailable"
            data = {"window_meta": {"app_name": row["app_name"], "title": row["window_title"]}}
            if not _matches(data, app_name, window_title_substring):
                return None
            return {"file_stem": stem, "availability": status, "timestamp": row["timestamp"],
                    "app_name": row["app_name"], "window_title": row["window_title"],
                    "visible_text": row["visible_text"], "url": row["url"], "source": "index",
                    "screenshot_available": False}
        if not _matches(data, app_name, window_title_substring):
            return None
        return _format_response(path, data, include_screenshot)


def availability(stem):
    from ..capture.catalog import locate
    try:
        if locate(stem).is_file() and not library.prefers_volume(stem):
            return "file_present"
        row = library.record(stem)
        if row is None:
            return "index_only"
        if (vault := library.reader()) is not None:
            vault.read(stem)  # only the selected search hits, never a collection scan
            return "archived"
        obj = library.object_path(paths.root(), stem)
        if obj.is_file() and not obj.is_symlink() and obj.stat().st_size == row[2]:
            return "archived"
        return "archive_unavailable"
    except library.Unavailable:
        return "archive_unavailable"
    except (OSError, ValueError):
        return "unverified"


def _index_info(stem):
    status = availability(stem)
    return {"availability": status, "source": "index",
            "screenshot_available": None if status in ("file_present", "archived") else False}


def read_recent_capture(
    *,
    at: str | None = None,
    file_stem: str | None = None,
    app_name: str | None = None,
    window_title_substring: str | None = None,
    include_screenshot: bool = False,
    max_age_minutes: int = 15,
) -> dict[str, Any] | None:
    """Return the capture that best matches the given time + filters.

    ``file_stem`` selects only that id and never substitutes a nearby capture.
    ``at`` None → newest matching capture overall.
    ``at`` set → nearest-in-time match, bounded by ``max_age_minutes`` on either side.
    """
    if file_stem is not None:
        return _exact(file_stem, app_name, window_title_substring, include_screenshot)

    target: datetime | None = _parse_at(at) if at else None

    stamped = ((stamp, p) for p in library.sources()
               if (stamp := _parse_stem(p.stem)) is not None)
    if target is None:
        choices = sorted(stamped, reverse=True)
    else:
        # Rank by elapsed time first. A successful filtered hit ends the read.
        def distance(item):
            return abs((target - item[0]).total_seconds())
        choices = sorted((item for item in stamped if distance(item) <= max_age_minutes * 60),
                         key=lambda item: (distance(item), *item))

    unavailable = None
    for ts, path in choices:
        if unavailable is not None and ts != target:
            return unavailable
        data = _load_capture(path)
        if data is None:
            if target == ts and unavailable is None and library.active():
                unavailable = _exact(path.stem, app_name, window_title_substring, False)
            continue
        if _matches(data, app_name, window_title_substring):
            return _format_response(path, data, include_screenshot)
    return unavailable


# ─── search_captures + current_context (FTS-backed) ───────────────────────


def search_captures(
    *,
    query: str,
    since: str | None = None,
    until: str | None = None,
    app_name: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """BM25 + snippet search over the S1 FTS index.

    Returns a list of light-weight hits — `file_stem` is the handle to follow
    up with `read_recent_capture(file_stem=<id>)`. Index-only evidence has no screenshot.
    """
    from .. import content_privacy
    with fts_store.cursor() as conn:
        found = {}
        for variant in content_privacy.query_variants(query):
            for hit in fts_store.search_captures(
                conn, query=variant, since=since, until=until,
                app_name=app_name, limit=limit,
            ):
                found.setdefault(hit.id, hit)
        hits = list(found.values())[:limit]
    return [
        {
            "timestamp": h.timestamp,
            "app_name": h.app_name,
            "bundle_id": h.bundle_id,
            "window_title": h.window_title,
            "url": h.url,
            "snippet": h.snippet,
            "rank": h.rank,
            "file_stem": h.id,
            **_index_info(h.id),
            "focused_role": h.focused_role,
            "focused_value_preview": (h.focused_value or "")[:200],
        }
        for h in hits
    ]


def _dedupe_recent_captures(
    rows: list[fts_store.CaptureHit], *, limit: int,
) -> list[fts_store.CaptureHit]:
    """Pick up to ``limit`` rows distinct by (app_name, window_title)."""
    seen: set[tuple[str, str]] = set()
    out: list[fts_store.CaptureHit] = []
    for r in rows:
        key = (r.app_name or "", r.window_title or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
        if len(out) >= limit:
            break
    return out


def _recent_timeline_blocks(
    conn: sqlite3.Connection, limit: int,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT start_time, end_time, entries, apps_used, capture_count
          FROM timeline_blocks
         ORDER BY end_time DESC
         LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            entries = json.loads(r["entries"] or "[]")
        except json.JSONDecodeError:
            entries = []
        try:
            apps = json.loads(r["apps_used"] or "[]")
        except json.JSONDecodeError:
            apps = []
        out.append(
            {
                "start_time": r["start_time"],
                "end_time": r["end_time"],
                "entries": entries,
                "apps_used": apps,
                "capture_count": r["capture_count"] or 0,
            }
        )
    # Newest first looks weird in a context block; reverse to time-ordered.
    return list(reversed(out))


def current_context(
    *,
    app_filter: str | None = None,
    headline_limit: int = 5,
    fulltext_limit: int = 3,
    timeline_limit: int = 8,
) -> dict[str, Any]:
    """One-shot snapshot of "what's happening on screen right now".

    Mirrors the payload Einsia-Partner auto-injects every chat turn:

      * ``recent_captures_headline`` — last N captures as ``[HH:MM] App — Title [Role]``
      * ``recent_captures_fulltext`` — top M captures deduped by (app, window),
        carrying the FULL visible_text + focused_element.value so the model can
        actually read what's on screen
      * ``recent_timeline_blocks`` — the last K LLM-summarized 1-min blocks
    """
    with fts_store.cursor() as conn:
        rows = fts_store.recent_captures(
            conn, app_name=app_filter, limit=max(headline_limit, 30),
        )
        full_rows = _dedupe_recent_captures(rows, limit=fulltext_limit)
        full: list[dict[str, Any]] = []
        for r in full_rows:
            visible = fts_store.get_capture_visible_text(conn, r.id)
            full.append(
                {
                    "timestamp": r.timestamp,
                    "app_name": r.app_name,
                    "window_title": r.window_title,
                    "url": r.url,
                    "focused_role": r.focused_role,
                    "focused_value": r.focused_value,
                    "visible_text": visible,
                    "file_stem": r.id, **_index_info(r.id),
                }
            )
        timeline = _recent_timeline_blocks(conn, timeline_limit)

    headlines: list[dict[str, Any]] = []
    for r in rows[:headline_limit]:
        ts_short = (r.timestamp or "")[11:16]  # HH:MM from ISO
        headlines.append(
            {
                "time": ts_short,
                "app_name": r.app_name,
                "window_title": r.window_title,
                "focused_role": r.focused_role,
                "file_stem": r.id, **_index_info(r.id),
            }
        )

    return {
        "recent_captures_headline": headlines,
        "recent_captures_fulltext": full,
        "recent_timeline_blocks": timeline,
    }
