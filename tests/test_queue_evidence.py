import hashlib
import json
import sqlite3
from contextlib import closing
from zoneinfo import ZoneInfo

import pytest

from openchronicle.queue_evidence import _match, correlate
from openchronicle.queue_guard import isolate

SID = "a" * 17
WINDOW = "Window: 2026-02-01 10:00 to 2026-02-01 10:05, 2"
ZONE = ZoneInfo("UTC")


def tables(c):
    c.executescript("""
        CREATE TABLE timeline_blocks(start_time,end_time,entries,capture_count);
        CREATE TABLE sessions(id,start_time,end_time,status,classified_end);
        CREATE TABLE entries(content,path,tags,superseded);
        INSERT INTO timeline_blocks VALUES('2026-02-01T10:00','2026-02-01T10:05','["app active, involving —"]',2);
    """)
    c.execute("INSERT INTO sessions VALUES(?,'2026-02-01T10:00Z','2026-02-01T10:05Z','reduced','2026-02-01T10:05Z')",
              (SID,))
    c.execute("INSERT INTO entries VALUES(?,'event-test','heuristic',0)", ("**Session " + SID + "** (10:00–10:05)",))


def test_match_requires_independent_evidence():
    with closing(sqlite3.connect(":memory:")) as c:
        tables(c)

        def obs(prefix, log=None):
            return _match(c, ZONE, "You are " + prefix, WINDOW, SID, log or {})[1]

        assert obs("the Classifier", {SID: {0}}) == "advanced_zero_writes_observed"
        assert obs("the Classifier", {SID: {0, 1}}) == "advanced_writes_unconfirmed"
        assert obs("summarizing") == "session_fallback_covers_window"
        assert obs("normalizing") == "fallback_pattern"
        c.execute("UPDATE timeline_blocks SET capture_count=3")
        c.execute("INSERT INTO sessions SELECT * FROM sessions")
        assert obs("normalizing") == obs("summarizing") == "unresolved"
        assert obs("malformed") == "unresolved"


def test_per_job_idempotent_mapping_preserves_all_history(tmp_path):
    tmp_path.chmod(0o700)
    (tmp_path / ".offline-copy").write_bytes(b"isolated-v1\n")
    q = tmp_path / "pa-shared-queue"
    q.mkdir()
    (q / "hold-upstream").touch()
    with closing(sqlite3.connect(tmp_path / "index.db")) as c, c:
        tables(c)
    p = q / "queue.sqlite3"
    with closing(sqlite3.connect(p)) as c, c:
        c.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,digest,privacy_revision,state,payload)")
        for i, prefix in enumerate(("the Classifier", "normalizing", "summarizing", "summarizing")):
            data = json.dumps({"messages": [{"content": "You are " + prefix + " " + WINDOW},
                                            {"content": "Session being classified: " + SID}]}).encode()
            c.execute("INSERT INTO jobs VALUES(?,?,'off','queued',?)", (str(i), hashlib.sha256(data).hexdigest(), data))
        before = c.execute("SELECT * FROM jobs").fetchall()
    (tmp_path / "logs").mkdir()
    logfile = tmp_path / "logs/writer.log"
    logfile.write_text("classifier " + SID + ": commit executed round=2 entries=0\n")
    isolate(tmp_path)
    for _ in range(2):
        assert sorted(correlate(tmp_path, "UTC").values()) == [1, 1, 2]
    logfile.write_text("")
    with pytest.raises(ValueError):
        correlate(tmp_path, "UTC")
    with closing(sqlite3.connect(p)) as c:
        assert c.execute("SELECT * FROM jobs").fetchall() == before
        assert c.execute("SELECT count(*) FROM queue_evidence").fetchone()[0] == 4
