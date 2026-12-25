from __future__ import annotations

import json
import logging
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openchronicle import config as config_mod
from openchronicle import paths
from openchronicle.session import store as session_store
from openchronicle.session import tick as session_tick
from openchronicle.store import entries as entries_mod
from openchronicle.store import files as files_mod
from openchronicle.store import fts
from openchronicle.writer import classifier as classifier_mod
from openchronicle.writer import classifier_budget as budget_mod
from openchronicle.writer import llm as llm_mod
from openchronicle.writer import session_reducer
from openchronicle.writer import tools as tools_mod

_TZ = timezone(timedelta(hours=8))


def _tool_call(name: str, args: dict[str, Any], cid: str = "c0") -> Any:
    fn = SimpleNamespace(
        name=name, arguments=json.dumps(args, ensure_ascii=False)
    )
    return SimpleNamespace(id=cid, function=fn)


def _response(tool_calls: list | None = None, text: str = "") -> Any:
    msg = SimpleNamespace(content=text or None, tool_calls=tool_calls or [])
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    return SimpleNamespace(choices=[choice])


def _seed_event_daily(day: str) -> tuple[str, str]:
    """Create event-YYYY-MM-DD.md with one entry; return (filename, entry_id)."""
    name = f"event-{day}.md"
    with fts.cursor() as conn:
        entries_mod.create_file(
            conn, name=name,
            description=f"Session log for {day}",
            tags=["event", "session", "daily"],
        )
        entry_id = entries_mod.append_entry(
            conn, name=name,
            content=(
                "**Session sess_abc** (10:00–10:45)\n\n"
                "The user spent 45 minutes in Cursor configuring a new "
                "Python project and said in a note: \"I prefer Cursor over "
                "VSCode now because the AI tab-complete is better.\"\n\n"
                "- [10:00-10:45, Cursor] edited project-root files, involving —\n"
            ),
            tags=["session", "sid:sess_abc"],
        )
    return name, entry_id


def test_classifier_appends_durable_preference(ac_root: Path, monkeypatch) -> None:
    day = "2026-04-21"
    name, entry_id = _seed_event_daily(day)

    # Scripted LLM: iter 1 → search, iter 2 → append, iter 3 → commit.
    script = [
        _response([_tool_call(
            "search_memory", {"query": "Cursor over VSCode"}, cid="c1",
        )]),
        _response([_tool_call(
            "append",
            {
                "path": "user-preferences.md",
                "content": "User prefers Cursor over VSCode because of its AI tab-complete.",
                "tags": ["editor", "preference"],
            },
            cid="c2",
        )]),
        _response([_tool_call(
            "commit", {"summary": "recorded Cursor-over-VSCode preference"}, cid="c3",
        )]),
    ]

    def fake_call_llm(cfg, stage, *, messages, tools=None, json_mode=False):
        assert stage == "classifier"
        return script.pop(0)

    monkeypatch.setattr(llm_mod, "call_llm", fake_call_llm)

    cfg = config_mod.load(ac_root / "config.toml")
    result = classifier_mod.classify_after_reduce(
        cfg, session_id="sess_abc", event_daily_path=name, just_written_entry_id=entry_id,
    )

    assert result.committed is True
    assert len(result.written_ids) == 1
    assert "Cursor-over-VSCode" in result.summary

    # Event-daily was NOT modified.
    evt = (paths.memory_dir() / name).read_text()
    assert evt.count("**Session sess_abc**") == 1

    # user-preferences.md got the new entry.
    pref = (paths.memory_dir() / "user-preferences.md").read_text()
    assert "Cursor over VSCode" in pref


def test_classifier_rejects_event_write(ac_root: Path, monkeypatch) -> None:
    day = "2026-04-22"
    name, entry_id = _seed_event_daily(day)

    # LLM tries to write back to event-* — must be rejected without committing.
    script = [
        _response([_tool_call(
            "append",
            {"path": name, "content": "should be blocked", "tags": ["x"]},
            cid="c1",
        )]),
        _response([_tool_call(
            "commit", {"summary": ""}, cid="c2",
        )]),
    ]

    def fake_call_llm(cfg, stage, *, messages, tools=None, json_mode=False):
        return script.pop(0)

    monkeypatch.setattr(llm_mod, "call_llm", fake_call_llm)

    cfg = config_mod.load(ac_root / "config.toml")
    result = classifier_mod.classify_after_reduce(
        cfg, session_id="sess_reject", event_daily_path=name, just_written_entry_id=entry_id,
    )

    # Committed=True (LLM called commit), but zero writes landed.
    assert result.committed is True
    assert result.written_ids == []


def test_classifier_empty_commit_when_nothing_classifiable(
    ac_root: Path, monkeypatch,
) -> None:
    day = "2026-04-23"
    name, entry_id = _seed_event_daily(day)

    script = [_response([_tool_call("commit", {"summary": ""}, cid="c1")])]

    def fake_call_llm(cfg, stage, *, messages, tools=None, json_mode=False):
        return script.pop(0)

    monkeypatch.setattr(llm_mod, "call_llm", fake_call_llm)

    cfg = config_mod.load(ac_root / "config.toml")
    result = classifier_mod.classify_after_reduce(
        cfg, session_id="sess_noop", event_daily_path=name, just_written_entry_id=entry_id,
    )

    assert result.committed is True
    assert result.written_ids == []
    assert result.iterations == 1


def test_classifier_skips_when_event_daily_missing(ac_root: Path) -> None:
    cfg = config_mod.load(ac_root / "config.toml")
    result = classifier_mod.classify_after_reduce(
        cfg,
        session_id="sess_no_file",
        event_daily_path="event-9999-99-99.md",
        just_written_entry_id="fake",
    )
    assert result.committed is False
    assert "no entries" in result.skipped_reason


class _ByteTokenizer:
    def encode(self, text, *, add_special_tokens=False):
        return SimpleNamespace(ids=list(text.encode()))

    def decode(self, ids, *, skip_special_tokens=False):
        return bytes(ids).decode(errors="ignore")


def _test_budget(limit):
    renderer = SimpleNamespace(
        IMAGE_PLACEHOLDER="<image>",
        encode_messages=lambda messages, **kwargs: json.dumps(messages, ensure_ascii=False),
    )
    return budget_mod.ClassifierBudget(limit, _ByteTokenizer(), renderer)


@pytest.mark.parametrize("duplicate", [False, True])
def test_classifier_budget_keeps_memory_write_and_commit_reachable(ac_root, monkeypatch, duplicate):
    budget = _test_budget(40_000)
    monkeypatch.setattr(budget_mod, "load", lambda _: budget)
    total_rounds = 11 if duplicate else 12
    calls = []
    captured_lookups = []

    def search(conn, *, query, top_k, include_superseded):
        captured_lookups.append(top_k)
        content = ("User prefers synthetic blue. " if duplicate else "") + "memory " * 5000
        return {"results": [{"id": "existing", "path": "user-preferences.md", "content": content}]}

    monkeypatch.setattr(tools_mod, "tool_search_memory", search)

    def completion(**kwargs):
        messages, tools = kwargs["messages"], kwargs["tools"]
        calls.append((messages, tools))
        i = len(calls)
        assert budget.count(messages, tools) <= budget.limit
        assert "SYNTHETIC_FOCUS" in messages[1]["content"]
        assert "部分内容因输入预算已省略" in messages[1]["content"]
        call_ids = [
            call["id"] for m in messages if m["role"] == "assistant"
            for call in m["tool_calls"]
        ]
        assert call_ids == [m["tool_call_id"] for m in messages if m["role"] == "tool"]
        if i <= 10:
            assert kwargs["tool_choice"] == "auto"
            return _response([_tool_call("search_memory", {"query": "test", "top_k": 100}, f"r{i}")])
        if i == 11:
            assert not {t["function"]["name"] for t in tools} & budget_mod.READ_TOOLS
            assert kwargs["tool_choice"] == "required"
            if duplicate:
                assert "User prefers synthetic blue." in messages[-1]["content"]
            if not duplicate:
                return _response([_tool_call("append", {
                    "path": "user-preferences.md", "content": "User prefers synthetic blue.", "tags": ["test"],
                }, f"r{i}")])
        else:
            assert {t["function"]["name"] for t in tools} == {"commit"}
            assert kwargs["tool_choice"] == {"type": "function", "function": {"name": "commit"}}
        return _response([_tool_call("commit", {"summary": ""}, f"r{i}")])

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=completion))
    cfg = config_mod.load(ac_root / "config.toml")
    context = (
        "## Session entries (focus — classify these)\nSYNTHETIC_FOCUS"
        "\n\n## Timeline blocks covering this session\n" + "events " * 7000
        + "\n\nIf you need earlier history or adjacent entity files, search memory."
    )
    with fts.cursor() as conn:
        entries_mod.write_preset_files(conn)
        if duplicate:
            entries_mod.append_entry(
                conn, name="user-preferences.md", content="User prefers synthetic blue.", tags=["test"],
            )
        result = classifier_mod._run_tool_loop(
            cfg, conn, session_id="synthetic", event_daily_path="event-2026-04-23.md", context=context,
        )
        indexed = conn.execute("SELECT COUNT(*) FROM entries WHERE path='user-preferences.md'").fetchone()[0]
    assert result.committed
    assert result.iterations == len(calls) == total_rounds
    assert captured_lookups == [4] * 10
    assert len(result.written_ids) == (0 if duplicate else 1)
    assert indexed == 1
    assert (paths.memory_dir() / "user-preferences.md").read_text().count("User prefers synthetic blue.") == indexed


def test_classifier_budget_blocks_unfittable_request_before_inference(ac_root, monkeypatch):
    monkeypatch.setattr(budget_mod, "load", lambda _: _test_budget(10))
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=lambda **kw: pytest.fail("sent oversized input")))
    with pytest.raises(budget_mod.ClassifierBudgetError, match="exceeds"):
        llm_mod.call_llm(
            config_mod.load(), "classifier", messages=[{"role": "user", "content": "required input " * 10}],
        )


@pytest.mark.parametrize("write_mode", ["create", "repeat", "missing_content", "index_error"])
def test_classifier_late_create_writes_first_entry_or_defers_commit(ac_root, monkeypatch, write_mode):
    monkeypatch.setattr(budget_mod, "load", lambda _: _test_budget(40_000))
    cfg = config_mod.load(ac_root / "config.toml")
    cfg.writer.max_tool_iterations = 3
    target = "project-fixture.md"
    fact = "Synthetic project releases always use the blue artifact bucket."
    args = {"path": target, "description": "Synthetic project conventions", "tags": ["fixture"]}
    if write_mode != "missing_content":
        args["content"] = fact
    rounds = []

    def completion(**kwargs):
        rounds.append(kwargs["tool_choice"])
        if len(rounds) == 1:
            return _response([_tool_call("search_memory", {"query": "artifact bucket"}, "r1")])
        if len(rounds) == 2:
            create = next(t["function"] for t in kwargs["tools"] if t["function"]["name"] == "create")
            assert "content" in create["parameters"]["required"]
            return _response([_tool_call("create", args, "r2")])
        assert kwargs["tool_choice"] == {"type": "function", "function": {"name": "commit"}}
        return _response([_tool_call("commit", {"summary": ""}, "r3")])

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=completion))
    if write_mode == "index_error":
        def fail_file_index(*args, **kwargs):
            raise RuntimeError("synthetic file index failure")

        monkeypatch.setattr(fts, "upsert_file", fail_file_index)

    with fts.cursor() as conn:
        if write_mode == "repeat":
            entries_mod.append_entry(conn, name=target, content=fact, tags=["fixture"],
                                     create_description="Synthetic project conventions")
        result = classifier_mod._run_tool_loop(
            cfg, conn, session_id="synthetic", event_daily_path="event-2026-04-23.md", context=fact,
        )
        indexed = conn.execute("SELECT id,content FROM entries WHERE path=?", (target,)).fetchall()
        file_row = conn.execute("SELECT entry_count FROM files WHERE path=?", (target,)).fetchone()

    memory_path = paths.memory_dir() / target
    if write_mode in {"create", "repeat"}:
        assert result.committed
        assert len(result.written_ids) == (write_mode == "create")
        assert len(rounds) == 3
        parsed = entries_mod.files_mod.read_file(memory_path)
        assert [(entry.id, entry.body) for entry in parsed.entries] == [tuple(row) for row in indexed]
        assert len(parsed.entries) == file_row[0] == 1
    else:
        assert not result.committed
        assert len(rounds) == 2
        assert not memory_path.exists()
        assert indexed == [] and file_row is None


def test_classifier_logs_partial_write_and_retries_append_once(ac_root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="openchronicle.writer")
    caplog.set_level(logging.INFO, logger="openchronicle.session")
    monkeypatch.setattr(budget_mod, "load", lambda _: _test_budget(40_000))
    monkeypatch.setenv("OPENCHRONICLE_LLM_MOCK", "0")
    cfg = config_mod.load()
    sid = "sess_0123456789ab"
    now = datetime.now().astimezone()
    start, end = now - timedelta(minutes=10), now - timedelta(minutes=1)
    event = f"event-{start:%Y-%m-%d}.md"
    target = "project-synthetic-private-name.md"
    fact = "SYNTHETIC_APPEND_BODY"
    create_body = "SYNTHETIC_REJECTED_CREATE_BODY"
    key = "SYNTHETIC_BEARER_KEY_NOT_FOR_LOGGING"
    queries = [
        _response([_tool_call("search_memory", {"query": "fixture"}, f"search-{i}")])
        for i in range(10)
    ]
    append = _tool_call("append", {"path": target, "content": fact, "tags": ["fixture"]}, "append")
    initial = iter([*queries, _response([
        _tool_call("create", {"path": target, "description": key, "content": create_body,
                             "tags": ["fixture"]}, "create"),
        append,
    ])])
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=lambda **kw: next(initial)))

    with fts.cursor() as conn:
        entries_mod.create_file(conn, name=target, description="Existing fixture", tags=["fixture"])
        entries_mod.create_file(conn, name=event, description="Synthetic session", tags=["event"])
        entries_mod.append_entry(conn, name=event, content="Synthetic activity summary", tags=[f"sid:{sid}"])
        session_store.insert(conn, session_store.SessionRow(id=sid, start_time=start, end_time=end, status="reduced"))
    caplog.clear()

    session_tick.classify_reduced(cfg, session_reducer.ReduceResult(
        session_id=sid, start_time=start, end_time=end, path=event, succeeded=True, written=False,
    ))
    with fts.cursor() as conn:
        row = session_store.get_by_id(conn, sid)
        assert row.last_error == session_store.CLASSIFICATION_PENDING
        assert row.classified_end is None
        indexed = conn.execute("SELECT id, content FROM entries WHERE path=?", (target,)).fetchall()
        assert len(indexed) == 1 and indexed[0]["content"] == fact
        entry_id = indexed[0]["id"]
        session_store.mark_classification_pending(conn, sid, next_retry_at=now - timedelta(seconds=1))
    md = files_mod.read_file(paths.memory_dir() / target)
    assert [(e.id, e.body) for e in md.entries] == [(entry_id, fact)]

    retry_rounds = []
    seen = []

    def retry_completion(**kwargs):
        messages = kwargs["messages"]
        retry_rounds.append(len(messages))
        if len(retry_rounds) == 1:
            return _response([append])
        if len(retry_rounds) == 2:
            seen.append(json.loads(messages[-1]["content"]))
            return _response([_tool_call("commit", {"summary": ""}, "commit")])
        return _response([])

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=retry_completion))
    assert session_tick.retry_once(cfg) == 1
    assert len(seen) == 1 and seen[0]["already_present"] is True and seen[0]["id"] == entry_id
    with fts.cursor() as conn:
        pending = session_store.get_by_id(conn, sid)
        assert pending.classified_end is None and pending.last_error == session_store.CLASSIFICATION_PENDING
        assert [tuple(r) for r in conn.execute("SELECT id, content FROM entries WHERE path=?", (target,))] == [(entry_id, fact)]
        session_store.mark_classification_pending(conn, sid, next_retry_at=now - timedelta(seconds=1))

    # Reconfirming the already-written append cannot discharge the rejected
    # create with a different body. Append that missing fact, then simulate
    # interruption before commit and retry both writes without duplicating.
    repair = _tool_call("append", {"path": target, "content": create_body, "tags": ["fixture"]}, "repair")
    interrupted = iter([_response([repair]), _response([])])
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=lambda **kw: next(interrupted)))
    assert session_tick.retry_once(cfg) == 1
    with fts.cursor() as conn:
        pending = session_store.get_by_id(conn, sid)
        assert pending.classified_end is None and pending.last_error == session_store.CLASSIFICATION_PENDING
        repaired_id = conn.execute("SELECT id FROM entries WHERE path=? AND content=?", (target, create_body)).fetchone()[0]
        session_store.mark_classification_pending(conn, sid, next_retry_at=now - timedelta(seconds=1))

    final = iter([_response([append, repair]), _response([_tool_call("commit", {"summary": ""})])])
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=lambda **kw: next(final)))
    assert session_tick.retry_once(cfg) == 1
    with fts.cursor() as conn:
        finished = session_store.get_by_id(conn, sid)
        assert finished.classified_end == end and not finished.last_error and finished.next_retry_at is None
        expected = [(entry_id, fact), (repaired_id, create_body)]
        indexed = conn.execute("SELECT id, content FROM entries WHERE path=? ORDER BY rowid", (target,))
        assert [tuple(r) for r in indexed] == expected
        assert conn.execute("SELECT entry_count FROM files WHERE path=?", (target,)).fetchone()[0] == 2
    md = files_mod.read_file(paths.memory_dir() / target)
    assert [(e.id, e.body) for e in md.entries] == expected
    assert md.entry_count == 2

    failures = [r for r in caplog.records if "write failed round=" in r.getMessage()]
    assert [r.getMessage() for r in failures] == [
        f"classifier {sid}: write failed round=11 tool=create category=file_exists",
    ]
    assert all(r.exc_info is None for r in failures)
    assert "terminal classification completed: entries=0" in caplog.text
    assert all(value not in caplog.text for value in (key, target, fact, create_body))


@pytest.mark.parametrize(("tool", "exception_type", "category"), [
    ("append", FileNotFoundError, "file_not_found"),
    ("create", PermissionError, "permission_denied"),
    ("append", sqlite3.OperationalError, "index_operational_error"),
])
def test_classifier_write_exception_log_has_only_safe_category(ac_root, monkeypatch, caplog, tool, exception_type, category):
    monkeypatch.setenv("OPENCHRONICLE_LLM_MOCK", "0")
    cfg = config_mod.load()
    cfg.writer.max_tool_iterations = 1
    sid = "sess_abcdef012345"
    marker = "SYNTHETIC_SECRET_IN_EXCEPTION"
    args = {"path": "topic-fixture.md", "content": "SYNTHETIC_PRIVATE_BODY", "tags": ["fixture"],
            "description": "SYNTHETIC_PRIVATE_DESCRIPTION"}

    def fail(*args, **kwargs):
        raise exception_type(marker)

    monkeypatch.setattr(entries_mod, "append_entry", fail)
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=lambda **kw: _response([_tool_call(tool, args)])))
    with fts.cursor() as conn:
        result = classifier_mod._run_tool_loop(cfg, conn, session_id=sid, event_daily_path="event-2026-01-01.md", context="fixture")
    assert not result.committed
    failures = [r for r in caplog.records if "write failed round=" in r.getMessage()]
    assert [r.getMessage() for r in failures] == [f"classifier {sid}: write failed round=1 tool={tool} category={category}"]
    assert failures[0].exc_info is None
    assert all(value not in caplog.text for value in (marker,args["path"],args["content"],args["description"]))
