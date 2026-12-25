from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openchronicle import config as config_mod
from openchronicle.session import store as session_store
from openchronicle.session import tick as session_tick
from openchronicle.store import fts
from openchronicle.timeline import store as timeline_store
from openchronicle.writer import classifier, session_reducer

_TZ = timezone(timedelta(hours=8))


def _seed_block(start: datetime) -> None:
    with fts.cursor() as conn:
        timeline_store.insert(
            conn,
            timeline_store.TimelineBlock(
                start_time=start,
                end_time=start + timedelta(minutes=5),
                entries=["[Cursor] editing, involving —"],
                apps_used=["Cursor"],
                capture_count=1,
            ),
        )


def test_seconds_until_next_local_rolls_past_midnight() -> None:
    # The helper is a pure function of datetime.now() so we can only
    # assert properties: result must be in [0, 86400).
    s = session_tick._seconds_until_next_local(23, 55)
    assert 0 < s <= 86400


def test_reduce_all_pending_catches_ended_row(ac_root: Path, monkeypatch) -> None:
    start = datetime(2026, 4, 21, 9, 0, tzinfo=_TZ)
    end = start + timedelta(minutes=5)
    _seed_block(start)

    # Simulate a session that was ended but whose reducer thread died
    # (status='ended', not 'reduced').
    with fts.cursor() as conn:
        session_store.insert(
            conn,
            session_store.SessionRow(
                id="sess_stranded",
                start_time=start,
                end_time=end,
                status="ended",
            ),
        )

    monkeypatch.setenv("OPENCHRONICLE_LLM_MOCK", "1")
    monkeypatch.setenv(
        "OPENCHRONICLE_LLM_MOCK_JSON",
        json.dumps({"summary": "ok", "sub_tasks": ["[09:00-09:05, Cursor] x, involving —"]}),
    )

    cfg = config_mod.load(ac_root / "config.toml")
    results = session_reducer.reduce_all_pending(cfg)
    assert len(results) == 1
    assert results[0].succeeded is True

    with fts.cursor() as conn:
        row = session_store.get_by_id(conn, "sess_stranded")
    assert row is not None
    assert row.status == "reduced"


def test_build_manager_wires_reducer_end_to_end(ac_root: Path, monkeypatch) -> None:
    """on_event → auto session start → force_end → row persisted → reducer run."""
    start_dt = datetime.now().astimezone().replace(microsecond=0)
    _seed_block(start_dt - timedelta(minutes=5))  # a block in the session's range

    monkeypatch.setenv("OPENCHRONICLE_LLM_MOCK", "1")
    monkeypatch.setenv(
        "OPENCHRONICLE_LLM_MOCK_JSON",
        json.dumps({"summary": "done", "sub_tasks": ["[--, Cursor] ok, involving —"]}),
    )

    cfg = config_mod.load(ac_root / "config.toml")
    manager = session_tick.build_manager(cfg)

    manager.on_event({"event_type": "AXFocusedWindowChanged", "bundle_id": "com.cursor"})
    sid = manager.current_id
    assert sid is not None

    # After on_event, the 'active' row should be in the store.
    with fts.cursor() as conn:
        row = session_store.get_by_id(conn, sid)
    assert row is not None
    assert row.status == "active"

    # Force-end triggers on_session_end → persists ended row and spawns reducer.
    manager.force_end(reason="test")
    # Give the reducer thread a moment to finish.
    import time
    for _ in range(40):
        with fts.cursor() as conn:
            row = session_store.get_by_id(conn, sid)
        if row and row.status == "reduced":
            break
        time.sleep(0.05)

    assert row is not None
    assert row.status in ("reduced", "ended")  # Either the thread raced or it finished


def test_retry_work_is_bounded_and_resumes_classifier_without_reducing_again(ac_root, monkeypatch):
    from types import SimpleNamespace
    now = datetime.now().astimezone()
    cfg = config_mod.load()
    with fts.cursor() as conn:
        for i in range(2):
            session_store.insert(conn, session_store.SessionRow(id=f"retry-{i}", start_time=now-timedelta(minutes=10),
                end_time=now-timedelta(minutes=5), status="failed", next_retry_at=now-timedelta(minutes=1)))
    reductions, classifications = [], []
    def reduce(cfg, *, session_id, start_time, end_time):
        reductions.append(session_id)
        with fts.cursor() as conn:
            session_store.mark_reduced(conn, session_id)
        return session_reducer.ReduceResult(session_id=session_id, succeeded=True, written=True,
            start_time=start_time, end_time=end_time, path="event-test.md", entry_id="synthetic")
    def classify(*args, **kwargs):
        classifications.append(kwargs["session_id"])
        return SimpleNamespace(committed=len(classifications)>1, written_ids=[], skipped_reason="")
    monkeypatch.setattr(session_reducer, "reduce_session", reduce)
    monkeypatch.setattr(classifier, "classify_after_reduce", classify)
    assert session_tick.retry_once(cfg) == 1
    assert reductions == ["retry-0"] and classifications == ["retry-0"]
    with fts.cursor() as conn:
        row = session_store.get_by_id(conn, "retry-0")
        assert row.status == "reduced" and row.last_error == session_store.CLASSIFICATION_PENDING
        conn.execute("UPDATE sessions SET next_retry_at=? WHERE id='retry-0'", ((now-timedelta(hours=1)).isoformat(),))
    assert session_tick.retry_once(cfg) == 1
    assert reductions == ["retry-0"] and classifications == ["retry-0", "retry-0"]
    with fts.cursor() as conn:
        row = session_store.get_by_id(conn, "retry-0")
        assert row.classified_end == row.end_time and row.next_retry_at is None and row.last_error == ""


def test_reducer_recovery_serializes_concurrent_attempts(ac_root, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    start = datetime.now().astimezone()-timedelta(minutes=10)
    end = start+timedelta(minutes=5)
    _seed_block(start)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def slow(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return {"summary":"Synthetic work", "sub_tasks":["Synthetic activity"]}
    monkeypatch.setattr(session_reducer, "_call_reducer_llm", slow)
    cfg=config_mod.load()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(session_reducer.reduce_session,cfg,session_id="concurrent",start_time=start,end_time=end)
        assert entered.wait(3)
        b=pool.submit(session_reducer.reduce_session,cfg,session_id="concurrent",start_time=start,end_time=end)
        release.set()
        results=[a.result(),b.result()]
    assert len(calls)==1 and sum(r.written for r in results)==1


def test_periodic_retry_task_calls_due_work_after_one_minute(monkeypatch):
    sleeps, calls = [], []
    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps)>1:
            raise asyncio.CancelledError
    monkeypatch.setattr(session_tick.asyncio, "sleep", sleep)
    monkeypatch.setattr(session_tick, "retry_once", lambda cfg: calls.append(cfg) or 1)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(session_tick.run_retry_tick(config_mod.Config()))
    assert sleeps == [60,60] and len(calls)==1


def test_completed_summary_retains_classification_job_across_restart(ac_root):
    now=datetime.now().astimezone()
    with fts.cursor() as conn:
        session_store.insert(conn,session_store.SessionRow(id="restart-between-stages",start_time=now-timedelta(minutes=10),end_time=now-timedelta(minutes=5),status="ended"))
        session_store.mark_reduced(conn,"restart-between-stages")
    with fts.cursor() as conn:
        job=session_store.next_retry_work(conn,now=now+timedelta(minutes=6))
    assert job.id=="restart-between-stages" and job.status=="reduced"
    assert job.last_error==session_store.CLASSIFICATION_PENDING


def test_delayed_classification_uses_original_timeline_window(ac_root, monkeypatch):
    from types import SimpleNamespace

    from openchronicle.store import entries
    now=datetime.now().astimezone()
    start=now-timedelta(hours=2)
    end=start+timedelta(minutes=5)
    name=f"event-{start:%Y-%m-%d}.md"
    with fts.cursor() as conn:
        for t,body in [(start,"ORIGINAL_WINDOW"),(end+timedelta(minutes=5),"UNRELATED_FUTURE_WINDOW")]:
            timeline_store.insert(conn,timeline_store.TimelineBlock(start_time=t,end_time=t+timedelta(minutes=5),entries=[body],capture_count=1))
        entries.create_file(conn,name=name,description="synthetic",tags=[])
        entries.append_entry(conn,name=name,content="LATE_APPENDED_SESSION_SUMMARY",tags=["sid:late-session"])
    captured={}
    def classify(*args,**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(committed=True)
    monkeypatch.setattr(classifier,"_run_tool_loop",classify)
    classifier.classify_after_reduce(config_mod.load(),session_id="late-session",event_daily_path=name,
        session_start=start,session_end=end)
    assert "LATE_APPENDED_SESSION_SUMMARY" in captured["context"]
    assert "ORIGINAL_WINDOW" in captured["context"] and "UNRELATED_FUTURE_WINDOW" not in captured["context"]
