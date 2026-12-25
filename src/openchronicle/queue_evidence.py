"""Offline correlation only. No credentials, replay, job transitions or inferred receipts."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from .queue_guard import cold_root


def observations(root):
    """Only accept complete classifier records, never include log lines in results."""
    result = {}
    pattern = re.compile(r"\bclassifier ([\w-]{17}): commit executed round=\d+ entries=(\d+)\s*$")
    for log in sorted((root / "logs").glob("writer.log*")):
        if not re.fullmatch(r"writer\.log(?:\.\d+)?", log.name):
            continue
        cold_root(root, log.relative_to(root))
        with log.open(errors="replace") as stream:
            for line in stream:
                if match := pattern.search(line):
                    result.setdefault(match[1], set()).add(int(match[2]))
    return result


def stage(x):
    for prefix, kind in (("You are normalizing", "timeline"), ("You are summarizing", "reducer"),
                         ("You are the Classifier", "classifier")):
        if x.startswith(prefix):
            return kind
    return "unknown"


def _match(index, zone, prefix, marker, sid, observations):
    kind = stage(prefix)
    if kind == "classifier" and re.fullmatch(r"[\w-]{17}", sid):
        session = index.execute("SELECT status,classified_end,end_time FROM sessions WHERE id=?", (sid,)).fetchone()
        if session and session[0] == "reduced" and all(session[1:]) and (
                datetime.fromisoformat(session[1]) >= datetime.fromisoformat(session[2])):
            if observations.get(sid) == {0}:
                return kind, "advanced_zero_writes_observed"
            return kind, "advanced_writes_unconfirmed"
    window = re.match(r"Window: (\d{4}-\d\d-\d\d \d\d:\d\d) to (\d{4}-\d\d-\d\d \d\d:\d\d)..(\d+)", marker)
    if window and kind in ("timeline", "reducer"):
        a, b = [datetime.fromisoformat(s).replace(tzinfo=zone) for s in window.groups()[:2]]
        if a >= b or any(t.utcoffset() != t.replace(fold=1).utcoffset() for t in (a, b)):
            return kind, "ambiguous"
        if kind == "timeline":
            blocks = index.execute("""SELECT capture_count,json_array_length(entries),
              (SELECT count(*) FROM json_each(entries) WHERE value LIKE '% worked in window %involving —'
               OR value LIKE '% active, involving —') FROM timeline_blocks
              WHERE substr(start_time,1,16)=? AND substr(end_time,1,16)=?""",
                                   (a.isoformat()[:16], b.isoformat()[:16])).fetchall()
            if len(blocks) == 1 and blocks[0][0] == int(window[3]) and blocks[0][1] > 0:
                return kind, "fallback_pattern" if blocks[0][1] == blocks[0][2] else "window_and_count"
        else:
            candidates = index.execute("""SELECT id FROM sessions WHERE end_time IS NOT NULL
                   AND unixepoch(start_time)<? AND unixepoch(end_time)>=?""",
                                       (a.timestamp() + 60, b.timestamp())).fetchall()
            if len(candidates) == 1:
                rows = index.execute("""SELECT substr(content,28,28),instr(tags,'heuristic') FROM entries
                    WHERE path LIKE 'event-%' AND substr(content,1,27)=? AND superseded=0""",
                                     ("**Session " + candidates[0][0],))
                spans = [(m[1], m[2]) for header, fallback in rows if fallback
                         and (m := re.search(r"(\d\d:\d\d)[–-](\d\d:\d\d)", header))]
                if a.date() == b.date() and any(start <= a.strftime("%H:%M") and end >= b.strftime("%H:%M")
                                               for start, end in spans):
                    return kind, "session_fallback_covers_window"
                return kind, "session_only"
    return kind, "unresolved"


def correlate(root, timezone):
    """Run only on a quiescent, marked copy. Use the original prompt timezone."""
    queue = "pa-shared-queue/queue.sqlite3"
    root = cold_root(root, "index.db", queue, "pa-shared-queue/hold-upstream")
    seen = observations(root)
    zone = ZoneInfo(timezone)
    uri = (root / "index.db").as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as index, closing(
            sqlite3.connect((root / queue).as_uri() + "?mode=rw", uri=True)) as db, db:
        index.execute("PRAGMA query_only=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_evidence(
                     job_id TEXT PRIMARY KEY, stage TEXT, observation TEXT)""")
        counts = Counter()
        # Project just the fixed template markers, never full messages or request data.
        rows = db.execute("""WITH projected AS (
            SELECT id,json_extract(cast(payload AS text),'$.messages[0].content') AS x,
                      json_extract(cast(payload AS text),'$.messages[1].content') AS y
            FROM jobs JOIN delivery ON id=job_id WHERE reason='legacy'
              AND phase IN ('quarantined','unknown') AND json_valid(cast(payload AS text)))
            SELECT id,substr(x,1,25),CASE WHEN instr(x,'Window: ')>0 THEN substr(x,instr(x,'Window: '),51) END,
            CASE WHEN instr(y,'Session being classified: ')>0 THEN
              substr(y,instr(y,'Session being classified: ')+26,17) END FROM projected""")
        for key, prefix, marker, sid in rows:
            try:
                kind, match = _match(index, zone, prefix or "", marker or "", sid or "", seen)
            except (ValueError, TypeError, OverflowError):
                kind, match = "unknown", "ambiguous"
            db.execute("INSERT OR IGNORE INTO queue_evidence VALUES(?,?,?)", (key, kind, match))
            if db.execute("SELECT stage,observation FROM queue_evidence WHERE job_id=?", (key,)).fetchone() != (kind, match):
                raise ValueError("Evidence changed; retain both snapshots for review")
            counts[kind + "/" + match] += 1
        if sum(counts.values()) != db.execute("""SELECT count(*) FROM delivery WHERE reason='legacy'
                                               AND phase IN ('quarantined','unknown')""").fetchone()[0]:
            raise ValueError("Incomplete queue evidence")
        return dict(counts)
