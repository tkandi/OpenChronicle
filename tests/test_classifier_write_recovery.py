"""Classifier write failures must survive tool turns and scheduled retries."""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from openchronicle.config import from_mapping
from openchronicle.session import store as sessions, tick
from openchronicle.store import entries, files, fts
from openchronicle.writer import classifier, llama_cpp, llm, session_reducer

SID = "sess_123456789abc"
PATH = "project-recovery.md"
FACT = "OrchidBurnet uses a blue build."
COMMIT = ("commit", {"summary": ""})
READ = ("search_memory", {"query": "OrchidBurnet"})


def config(native=False):
    return from_mapping({"models": {"default": {
        "model": "openai/synthetic", "base_url": "https://example.invalid/v1",
        "llama_cpp": native, "max_tokens": 2048, "api_key_env": "",
    }}})


def create(path=PATH, content=FACT):
    args = {"path": path, "tags": [], "description": "Synthetic conventions"}
    if content is not None:
        args["content"] = content
    return "create", args


def append(content=FACT, path=PATH):
    return "append", {"path": path, "content": content, "tags": []}


def replace(old, body=FACT):
    return "supersede", {"path": PATH, "old_entry_id": old, "new_content": body, "reason": "updated"}


def reply(*calls):
    tools = [SimpleNamespace(id=f"call{i}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
             for i, (name, args) in enumerate(calls)]
    message = SimpleNamespace(content=None, tool_calls=tools)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")])


def script(monkeypatch, *rounds):
    remaining = iter(rounds)
    calls = []

    def complete(*args, **kwargs):
        calls.append(kwargs["messages"][-1]["content"])
        turn = next(remaining, [])
        if isinstance(turn, BaseException):
            raise turn
        return reply(*turn)

    monkeypatch.setattr(llm, "call_llm", complete)
    return calls


def classify(monkeypatch, *rounds, sid=SID):
    script(monkeypatch, *rounds)
    with fts.cursor() as conn:
        return classifier._run_tool_loop(config(), conn, session_id=sid, event_daily_path="event-test.md",
                                         context="Synthetic project activity")


def check_entry(path=PATH, count=1):
    target = files.memory_path(path)
    actual = files.read_file(target).entries if target.exists() else []
    ids = [e.id for e in actual if e.body.split("\n<!-- supersedes:")[0] == FACT]
    with fts.cursor() as conn:
        hits = [h.id for h in fts.search(conn, query="OrchidBurnet") if h.path == path and h.content == FACT]
        assert ids == hits and len(ids) == count
        assert len(actual) == conn.execute("SELECT count(*) FROM entries WHERE path=?", (path,)).fetchone()[0]


@pytest.mark.parametrize("tail", [
    [[COMMIT]], [[READ], [COMMIT]], [[COMMIT], [READ], [COMMIT]],
    [[create("project-elsewhere.md")], [COMMIT]],
    [[create(content="Unrelated fact")], [COMMIT]],
    [[("append", {"path": "event-test.md", "content": FACT})], [COMMIT]],
])
def test_unrelated_turns_cannot_clear_failed_write(ac_root, monkeypatch, tail):
    # The target of this append doesn't exist. A successful create of the
    # same fact in the same file is a valid correction.
    result = classify(monkeypatch, [append()], *tail)
    assert not result.committed
    assert classify(monkeypatch, [COMMIT], sid="another-session").committed
    assert not classify(monkeypatch, [COMMIT]).committed
    fix = append() if files.memory_path(PATH).exists() else create()
    assert classify(monkeypatch, [fix], [COMMIT]).committed
    check_entry()


def test_each_write_needs_its_own_repair_and_a_fresh_commit(ac_root, monkeypatch):
    other = "project-other.md"
    assert not classify(monkeypatch, [COMMIT, append(), append("Second"), append(path=other)],
                        [create(), append("Second"), COMMIT]).committed
    assert not classify(monkeypatch, [append(), COMMIT]).committed
    assert not classify(monkeypatch, [COMMIT, create(other)]).committed
    assert classify(monkeypatch, [COMMIT]).committed
    check_entry()
    check_entry(other)


def test_repaired_before_commit_same_turn_and_confirmed_duplicate(ac_root, monkeypatch):
    assert classify(monkeypatch, [create(content=None), create(), COMMIT]).committed
    assert not classify(monkeypatch, [append("")], [COMMIT]).committed
    result = classify(monkeypatch, [append(path=PATH.removesuffix(".md")), COMMIT])
    assert result.committed and not result.written_ids
    check_entry()


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("delay", [3, 6])
@pytest.mark.parametrize("fault", ["missing", "io"])
def test_terminal_retry_requires_repair(ac_root, monkeypatch, native, delay, fault):
    cfg = config(native)
    start = datetime.now().astimezone().replace(second=0, microsecond=0) - timedelta(hours=1)
    end = start + timedelta(minutes=4)
    event = f"event-{start:%Y-%m-%d}.md"
    stamp = (start + timedelta(minutes=delay)).strftime("%Y-%m-%dT%H:%M")
    monkeypatch.setattr(entries, "_now_iso_minute", lambda: stamp)
    with fts.cursor() as conn:
        sessions.insert(conn, sessions.SessionRow(id=SID, start_time=start, end_time=end, status="reduced"))
        entries.append_entry(conn, name=event, content="Synthetic summary", tags=[f"sid:{SID}"],
                             create_description="Session")
    reduced = session_reducer.ReduceResult(session_id=SID, succeeded=True, written=True, path=event,
                                           start_time=start, end_time=end)

    def assert_pending_and_make_due():
        with fts.cursor() as conn:
            row = sessions.get_by_id(conn, SID)
            assert row.classified_end is None and row.last_error == sessions.CLASSIFICATION_PENDING
            assert row.next_retry_at and sessions.next_retry_work(conn, now=row.next_retry_at).id == SID
            if native:
                assert not conn.execute("SELECT 1 FROM classifier_batches").fetchone()
            sessions.mark_classification_pending(conn, SID, next_retry_at=start)
        check_entry(count=0)

    with monkeypatch.context() as m:
        if fault == "io":
            def fail(*args, **kwargs):
                raise OSError("simulated write failure")
            m.setattr(entries, "append_entry", fail)
        script(m, [create(content=None if fault == "missing" else FACT)], [COMMIT])
        tick.classify_reduced(cfg, reduced)
    assert_pending_and_make_due()
    script(monkeypatch, [COMMIT])
    assert tick.retry_once(cfg) == 1
    assert_pending_and_make_due()
    script(monkeypatch, [create()], [COMMIT])
    assert tick.retry_once(cfg) == 1
    assert tick.retry_once(cfg) == 0
    with fts.cursor() as conn:
        row = sessions.get_by_id(conn, SID)
        assert row.classified_end == end and not row.last_error and row.next_retry_at is None
        if native:
            assert conn.execute("SELECT count(*) FROM classifier_batches").fetchone()[0] == 1
    check_entry()


@pytest.mark.parametrize("operation", ["append", "supersede"])
@pytest.mark.parametrize("failure", ["interrupt", "index"])
def test_partial_write_can_be_retried_exactly_once(ac_root, monkeypatch, operation, failure):
    with fts.cursor() as conn:
        old = entries.append_entry(conn, name=PATH, content="Previous", tags=[], create_description="Test")
    mutation = append() if operation == "append" else replace(old)
    if failure == "interrupt":
        result = classify(monkeypatch, [mutation], RuntimeError("synthetic outage"))
    else:
        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic index error")

        with monkeypatch.context() as m:
            m.setattr(fts, "insert_entry", fail)
            result = classify(m, [mutation], [COMMIT])
        check_entry(count=0)
        assert not classify(monkeypatch, [COMMIT]).committed
    assert not result.committed
    retry = classify(monkeypatch, [mutation], [COMMIT])
    assert retry.committed
    assert len(retry.written_ids) == int(failure == "index")
    check_entry()
    with fts.cursor() as conn:
        assert conn.execute("SELECT superseded FROM entries WHERE id=?", (old,)).fetchone()[0] == (
            operation == "supersede"
        )


def test_supersede_requires_original_target_and_body(ac_root, monkeypatch):
    with fts.cursor() as conn:
        one = entries.append_entry(conn, name=PATH, content="Original", tags=[], create_description="Test")
        two = entries.append_entry(conn, name=PATH, content="Another", tags=[])

    def fail(*args, **kwargs):
        raise OSError("synthetic outage")

    with monkeypatch.context() as m:
        m.setattr(entries, "supersede_entry", fail)
        assert not classify(m, [replace(one)], [COMMIT]).committed
    other = replace(two, "Different update")
    assert not classify(monkeypatch, [other], [COMMIT]).committed
    assert classify(monkeypatch, [replace(one)], [COMMIT]).committed
    check_entry()


def test_split_batch_keeps_receipt_but_retries_incomplete_writes(ac_root, monkeypatch):
    cfg = config(True)
    name = "event-2026-05-01.md"
    with fts.cursor() as conn:
        entries.create_file(conn, name=name, description="Synthetic", tags=[])
        for marker in ("OneSource", "TwoSource"):
            entries.append_entry(conn, name=name, content=marker, tags=[f"sid:{SID}"])

    calls = []
    turns = iter([[create("topic-previous.md"), COMMIT], [append()], [COMMIT], [],
                  [COMMIT], [], [create()], [COMMIT]])

    def complete(*args, messages, **kwargs):
        text = messages[1]["content"]
        if "OneSource" in text and "TwoSource" in text:
            raise llama_cpp.InputTooLong
        calls.append("first" if "OneSource" in text else "second")
        return reply(*next(turns))

    monkeypatch.setattr(llm, "call_llm", complete)
    for expected in (False, False, True, True):
        result = classifier.classify_after_reduce(cfg, session_id=SID, event_daily_path=name)
        assert result.committed is expected
        with fts.cursor() as conn:
            assert conn.execute("SELECT count(*) FROM classifier_batches").fetchone()[0] == 1 + expected
    assert calls == ["first"] + ["second"] * 7
    check_entry()
    check_entry("topic-previous.md")


def _active_tick(monkeypatch, cfg, start):
    manager = SimpleNamespace(current_snapshot=lambda: (SID, start))
    times = iter([True, False])

    async def sleep(_seconds):
        if not next(times):
            raise asyncio.CancelledError

    monkeypatch.setattr(tick.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tick.run_classifier_tick(cfg, manager))


@pytest.mark.parametrize("native", [False, True])
def test_active_tick_does_not_skip_unresolved_window(ac_root, monkeypatch, native):
    cfg = config(native)
    start = datetime.now().astimezone() - timedelta(hours=2)
    event = f"event-{start:%Y-%m-%d}.md"
    with fts.cursor() as conn:
        sessions.insert(conn, sessions.SessionRow(id=SID, start_time=start, status="active"))
        entries.append_entry(conn, name=event, content="Synthetic", tags=[f"sid:{SID}"],
                             create_description="Session")

    def once(*turns):
        script(monkeypatch, *turns)
        _active_tick(monkeypatch, cfg, start)
        with fts.cursor() as conn:
            return sessions.get_by_id(conn, SID).classified_end

    assert once([append()], [COMMIT]) is None
    assert once([COMMIT]) is None
    with monkeypatch.context() as m:
        m.setattr(classifier, "_focus_entries_in_range", lambda **kwargs: [])
        assert once([COMMIT]) is None
    assert once([create()], [COMMIT]) is not None
    check_entry()


def test_failed_last_turn_survives_a_new_empty_retry(ac_root, monkeypatch):
    cfg = config(True)
    cfg.writer.max_tool_iterations = 3
    event = "event-2026-05-01.md"
    with fts.cursor() as conn:
        entries.append_entry(conn, name=event, content="Synthetic", tags=[f"sid:{SID}"],
                             create_description="Session")
    calls = script(monkeypatch, [READ], [create(content=None)], [COMMIT])
    assert not classifier.classify_after_reduce(cfg, session_id=SID, event_daily_path=event).committed
    assert len(calls) == 2
    script(monkeypatch, [COMMIT])
    assert not classifier.classify_after_reduce(cfg, session_id=SID, event_daily_path=event).committed
    script(monkeypatch, [create()], [COMMIT])
    assert classifier.classify_after_reduce(cfg, session_id=SID, event_daily_path=event).committed
    check_entry()


def test_partial_append_retry_requires_each_distinct_fact(ac_root, monkeypatch):
    with fts.cursor() as conn:
        entries.create_file(conn, name=PATH, description="Test", tags=[])
    real = entries.append_entry

    def fail_first(*args, **kwargs):
        if kwargs["content"] == FACT:
            raise OSError("synthetic outage")
        return real(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(entries, "append_entry", fail_first)
        assert not classify(m, [append(), append("Other")], [COMMIT]).committed
    assert not classify(monkeypatch, [append("Other")], [COMMIT]).committed
    assert classify(monkeypatch, [append(), append("Other")], [COMMIT]).committed
    assert len(files.read_file(files.memory_path(PATH)).entries) == 2
    check_entry()


@pytest.mark.parametrize("tool", ["create", "append", "supersede"])
def test_incomplete_operation_can_be_corrected_but_not_abandoned(ac_root, monkeypatch, tool):
    if tool != "create":
        with fts.cursor() as conn:
            old = entries.append_entry(conn, name=PATH, content="Previous", tags=[], create_description="Test")
    if tool == "supersede":
        valid = replace(old)
        incomplete = (tool, {k: v for k, v in valid[1].items() if k != "old_entry_id"})
        unrelated = append("Unrelated fact")
    elif tool == "create":
        incomplete, valid = (tool, {}), create()
        unrelated = append("Unrelated fact", "user-profile.md")
        with fts.cursor() as conn:
            entries.write_preset_files(conn)
    else:
        incomplete, valid = (tool, {}), append()
        unrelated = create("project-unrelated.md", "Other")
    assert not classify(monkeypatch, [incomplete, COMMIT]).committed
    other = classify(monkeypatch, [unrelated], [COMMIT])
    assert other.written_ids and not other.committed
    assert not classify(monkeypatch, [COMMIT]).committed
    assert classify(monkeypatch, [valid], [COMMIT]).committed
    check_entry()


def test_one_confirmation_cannot_clear_two_independent_failures(ac_root, monkeypatch):
    with fts.cursor() as conn:
        entries.create_file(conn, name=PATH, description="Existing", tags=[])

    def fail(*args, **kwargs):
        raise OSError("synthetic outage")

    with monkeypatch.context() as m:
        m.setattr(entries, "append_entry", fail)
        assert not classify(m, [append(""), append()]).committed
    assert not classify(monkeypatch, [append()], [COMMIT]).committed
    assert not classify(monkeypatch, [COMMIT]).committed
    assert classify(monkeypatch, [append("Second")], [COMMIT]).committed
    check_entry()


def test_stale_active_tick_cannot_clear_terminal_retry(ac_root, monkeypatch):
    start = datetime.now().astimezone() - timedelta(hours=1)
    end = start + timedelta(minutes=5)
    with fts.cursor() as conn:
        sessions.insert(conn, sessions.SessionRow(id=SID, start_time=start, end_time=end, status="active"))

    def finish_session(*args, **kwargs):
        with fts.cursor() as conn:
            sessions.mark_reduced(conn, SID)
        return classifier.ClassifyResult(SID, committed=True)

    monkeypatch.setattr(classifier, "classify_window", finish_session)
    _active_tick(monkeypatch, config(), start)
    with fts.cursor() as conn:
        row = sessions.get_by_id(conn, SID)
        assert row.classified_end is None and row.last_error == sessions.CLASSIFICATION_PENDING


def test_lookup_failure_before_dispatch_cannot_turn_into_empty_commit(ac_root, monkeypatch):
    with fts.cursor() as conn:
        entries.create_file(conn, name=PATH, description="Test", tags=[])
    alias = "project-temporary.md"
    write = append(path=alias)

    def unavailable(path):
        raise classifier.content_privacy.PrivacyBlocked("vault_unavailable")

    monkeypatch.setattr(classifier.content_privacy, "resolve_memory_path", unavailable)
    with pytest.raises(classifier.content_privacy.PrivacyBlocked):
        classify(monkeypatch, [write])
    monkeypatch.setattr(classifier.content_privacy, "resolve_memory_path", lambda path: PATH)
    assert not classify(monkeypatch, [COMMIT]).committed
    assert classify(monkeypatch, [write], [COMMIT]).committed
    check_entry()


def test_reject_unverified_duplicate_and_retry_after_interrupted_confirmation(ac_root, monkeypatch):
    class Interrupted(BaseException):
        pass

    real = classifier.tools_mod.dispatch

    def interrupted(*args, **kwargs):
        result = real(*args, **kwargs)
        assert result["ok"]
        raise Interrupted

    with monkeypatch.context() as m:
        m.setattr(classifier.tools_mod, "dispatch", interrupted)
        with pytest.raises(Interrupted):
            classify(m, [create()])
    assert not classify(monkeypatch, [COMMIT]).committed
    check_entry()
    with fts.cursor() as conn:
        conn.execute("DELETE FROM entries WHERE path=?", (PATH,))
    assert not classify(monkeypatch, [create()], [COMMIT]).committed
    assert len(files.read_file(files.memory_path(PATH)).entries) == 1
    with fts.cursor() as conn:
        entries.rebuild_index(conn)
    result = classify(monkeypatch, [create()], [COMMIT])
    assert result.committed and not result.written_ids
    check_entry()


def test_same_body_does_not_satisfy_a_different_supersede(ac_root, monkeypatch):
    with fts.cursor() as conn:
        one = entries.append_entry(conn, name=PATH, content="Earlier", tags=[], create_description="Test")
        two = entries.append_entry(conn, name=PATH, content="Later", tags=[])
    invalid = replace(one)
    invalid[1].pop("reason")
    assert not classify(monkeypatch, [invalid], [replace(two)], [COMMIT]).committed
    assert not classify(monkeypatch, [replace(two)], [COMMIT]).committed
    assert classify(monkeypatch, [replace(one)], [COMMIT]).committed
    assert len(files.read_file(files.memory_path(PATH)).entries) == 4

# A transport-only failure is not the same thing as a persistent unresolved write.
def _seed_conflict(monkeypatch, native):
    cfg = config(native)
    now = datetime.now().astimezone()
    start = now.replace(hour=1, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = start + timedelta(minutes=12)
    event = f"event-{start:%Y-%m-%d}.md"
    monkeypatch.setattr(entries, "_now_iso_minute", lambda: (start+timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M"))
    with fts.cursor() as db:
        sessions.insert(db, sessions.SessionRow(id=SID, start_time=start, end_time=end, status="reduced"))
        entries.append_entry(db, name=event, content="Synthetic summary", tags=[f"sid:{SID}"],
                             create_description="Session")
        entries.append_entry(db, name=PATH, content="A different fact", tags=[], create_description="Existing")
    result = session_reducer.ReduceResult(session_id=SID, succeeded=True, written=True, path=event,
                                          start_time=start, end_time=end)
    script(monkeypatch, [create(), create(content="Second"), create(content="Third")], [COMMIT])
    tick.classify_reduced(cfg, result)
    return cfg, result


def _due():
    with fts.cursor() as db:
        db.execute("UPDATE sessions SET next_retry_at=start_time WHERE id=?", (SID,))


def _unresolved(db):
    return set(tuple(row) for row in db.execute(
        "SELECT batch,operation FROM classifier_pending_writes WHERE session_id=?", (SID,)))


@pytest.mark.parametrize("native", [False, True])
def test_stalled_session_is_bounded_without_blocking_following_jobs(ac_root, monkeypatch, native):
    cfg, reduced = _seed_conflict(monkeypatch, native)
    with fts.cursor() as db:
        prior = _unresolved(db)
        assert len(prior) == 3
    attempts = []
    for _ in range(8):
        _due()
        script(monkeypatch, [COMMIT])
        attempts.append(tick.retry_once(cfg))
    assert attempts == [1, 1, 1, 0, 0, 0, 0, 0]
    now = datetime.now().astimezone()
    with fts.cursor() as db:
        assert _unresolved(db) == prior
        row = sessions.get_by_id(db, SID)
        assert not row.classified_end and row.last_error == sessions.CLASSIFICATION_PENDING
        assert sessions.next_retry_work(db, now=now+timedelta(days=100)) is None
        if native:
            assert not db.execute("SELECT 1 FROM classifier_batches").fetchone()
        sessions.insert(db, sessions.SessionRow(id="other", start_time=now-timedelta(minutes=7),
                                                end_time=now-timedelta(minutes=4), status="failed"))
        assert sessions.next_retry_work(db, now=now).id == "other"
    monkeypatch.setattr(session_reducer, "reduce_session", lambda *a, **kw: session_reducer.ReduceResult(
        session_id=kw["session_id"], succeeded=False, written=False))
    assert tick.retry_once(cfg) == 1
    # A verified correction still works without resetting or discarding the ledger.
    script(monkeypatch, [append(), append("Second"), append("Third")], [COMMIT])
    tick.classify_reduced(cfg, reduced)
    with fts.cursor() as db:
        assert not _unresolved(db)
        assert sessions.get_by_id(db, SID).classified_end == reduced.end_time
    check_entry()


def test_untracked_existing_failures_are_visible_without_replay(ac_root, monkeypatch):
    from openchronicle import cli
    cfg, _ = _seed_conflict(monkeypatch, True)
    _due()
    with fts.cursor() as db:
        prior = _unresolved(db)
        db.execute("DROP TABLE IF EXISTS classifier_retry_guard")
    calls = script(monkeypatch, [COMMIT])
    assert tick.retry_once(cfg) == 0 and not calls
    with fts.cursor() as db:
        assert set(_unresolved(db)) == prior
        assert len(prior) == 3
    status = cli._status_payload(cfg, model_checks=False)["classification_writes"]
    assert status == {"operations": 3, "sessions": 1, "needs_review": 1, "untracked": 1}
    assert all(x not in json.dumps(status) for x in (SID, PATH, FACT))


def test_retry_only_resets_on_verified_progress(ac_root, monkeypatch):
    cfg, _ = _seed_conflict(monkeypatch, True)
    for _ in range(2):
        _due()
        script(monkeypatch, [COMMIT])
        assert tick.retry_once(cfg) == 1
    _due()
    script(monkeypatch, [append()], [COMMIT])
    assert tick.retry_once(cfg) == 1
    with fts.cursor() as db:
        assert len(_unresolved(db)) == 2
    for _ in range(3):
        _due()
        script(monkeypatch, [append("Unrelated fact")], [COMMIT])
        assert tick.retry_once(cfg) == 1
    _due()
    assert tick.retry_once(cfg) == 0
    check_entry()


def test_crash_after_claim_does_not_reset_budget(ac_root, monkeypatch):
    cfg, _ = _seed_conflict(monkeypatch, False)
    def crash(*args, **kwargs):
        raise RuntimeError('simulated process stop')
    monkeypatch.setattr(tick, "classify_reduced", crash)
    for _ in range(3):
        _due()
        with pytest.raises(RuntimeError, match='simulated process stop'):
            tick.retry_once(cfg)
    _due()
    assert tick.retry_once(cfg) == 0
    with fts.cursor() as db:
        assert len(_unresolved(db)) == 3
        assert not sessions.get_by_id(db, SID).classified_end

def test_guidance_keeps_body_and_file_identity(ac_root, monkeypatch):
    with fts.cursor() as db:
        entries.append_entry(db, name=PATH, content="Initial", tags=[], create_description="Existing")
    calls = script(monkeypatch, [create()], [append()], [COMMIT])
    with fts.cursor() as db:
        result = classifier._run_tool_loop(config(), db, session_id=SID, event_daily_path="event-test.md",
                                           context="Synthetic project activity")
        assert result.committed and not _unresolved(db)
    warning = json.loads(calls[1])
    assert warning["error_code"] == "file_exists" and "identical content" in warning["hint"]
    assert FACT not in calls[1] and PATH not in calls[1]
    check_entry()


def test_growing_unconfirmed_set_does_not_buy_more_attempts(ac_root, monkeypatch):
    cfg, _ = _seed_conflict(monkeypatch, True)
    for i in range(3):
        _due()
        script(monkeypatch, [create(content=f"Different {i}")], [COMMIT])
        assert tick.retry_once(cfg) == 1
    _due()
    assert tick.retry_once(cfg) == 0
    with fts.cursor() as db:
        assert len(_unresolved(db)) == 6
        assert sessions.classification_writes(db)["needs_review"] == 1
        assert not sessions.reserve_classification_retry(db, SID)
        assert not sessions.get_by_id(db, SID).classified_end


def test_no_unconfirmed_operations_leave_normal_retry_untouched(ac_root, monkeypatch):
    cfg = config()
    start = datetime.now().astimezone() - timedelta(minutes=11)
    with fts.cursor() as db:
        sessions.insert(db, sessions.SessionRow(id=SID, start_time=start, end_time=start+timedelta(minutes=4),
                                                status="reduced"))
        sessions.mark_classification_pending(db, SID, next_retry_at=start)
        assert sessions.classification_writes(db)["operations"] == 0
    assert tick.retry_once(cfg) == 1
    with fts.cursor() as db:
        assert sessions.get_by_id(db, SID).classified_end == start+timedelta(minutes=4)
