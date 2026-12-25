from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from openchronicle.config import from_mapping
from openchronicle.prompts import load as load_prompt
from openchronicle.session import tick as session_tick
from openchronicle import paths
from openchronicle.store import entries, files, fts
from openchronicle.timeline import aggregator
from openchronicle.timeline import store as timeline_store
from openchronicle.writer import classifier, compact, llama_cpp, llm


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path))
    return tmp_path


def _config(**values):
    return from_mapping({"models": {"default": {
        "model": "openai/test-model", "base_url": "https://example.invalid/v1",
        "llama_cpp": True, "max_tokens": 2048, "api_key_env": "", **values,
    }}})


def test_template_uses_wire_tools_and_checks_active_context(isolated, monkeypatch):
    calls = []
    window = 65_536

    def request(_route, path, payload=None, **_kwargs):
        calls.append((path, payload))
        if path == "/props":
            return {"default_generation_settings": {"n_ctx": window}}
        if path == "/apply-template":
            return {"prompt": "rendered conversation"}
        if path == "/tokenize":
            assert payload == {"content": "rendered conversation", "add_special": True, "parse_special": True}
            return {"tokens": [7] * 35_000}
        return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 35_000, "completion_tokens": 1}, "model": "test-model"}

    monkeypatch.setattr(llama_cpp.Route, "request", request)
    cfg = _config()
    messages = [
        {"role": "user", "content": "合成内容"},
        {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "lookup", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "{}"},
    ]
    tools = [{"type": "function", "function": {"name": "commit"}}]
    choice = {"type": "function", "function": {"name": "commit"}}
    result = llm.call_llm(cfg, "classifier", messages=messages, tools=tools, tool_choice=choice, reserve_tokens=2_048)
    assert result.usage.prompt_tokens == 35_000
    counted = calls[1][1]
    assert counted == calls[3][1]
    assert (counted["messages"], counted["tools"], counted["tool_choice"]) == (messages, tools, choice)
    assert counted["chat_template_kwargs"] == {"enable_thinking": False}

    calls.clear()
    window = 32_768
    with pytest.raises(llama_cpp.InputTooLong):
        llm.call_llm(cfg, "classifier", messages=messages, tools=tools, tool_choice=choice, reserve_tokens=2_048)
    assert [path for path, _ in calls] == ["/props", "/apply-template", "/tokenize"]


@pytest.mark.parametrize("credential", ["api_key", "api_key_env"])
def test_llama_route_rejects_inherited_secrets(credential):
    with pytest.raises(llama_cpp.RouteError, match="requires empty"):
        llama_cpp.Route.from_config(_config(**{credential: "unrelated-credential"}).model_for("timeline"))


def test_timeline_keeps_sources_when_split_and_llm_drops_links(isolated, monkeypatch):
    cfg = _config()
    start = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    captures = []
    sent = []
    for number in range(35):
        path = isolated / f"capture-{number}.json"
        body = {"url": f"https://example.invalid/capture/{number}/", "timestamp": start.isoformat(),
                "window_meta": {"app_name": "Notes", "title": f"Capture {number}"},
                "focused_element": {"is_editable": True, "role": "AXTextArea", "value": f"Draft {number}"}}
        path.write_text(json.dumps(body))
        captures.append(path)

    def convert(_cfg, _stage, *, messages, **_kwargs):
        prompt = messages[0]["content"]
        if prompt.count("https://example.invalid/capture/") > 5:
            raise llama_cpp.InputTooLong
        sent.append(prompt)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"entries":["[Notes] worked"]}'))])

    monkeypatch.setattr(llm, "call_llm", convert)
    with fts.cursor() as conn:
        block = aggregator.produce_block_for_window(
            cfg, conn, start=start, end=end, capture_index=SimpleNamespace(between=lambda *_: captures),
        )
        assert aggregator.produce_block_for_window(
            cfg, conn, start=start, end=end, capture_index=SimpleNamespace(between=lambda *_: captures),
        ) is None
    assert block.capture_count == 35 and len(sent) > 1
    assert all(f"https://example.invalid/capture/{n}/" in "\n".join(block.entries) for n in range(35))


def test_timeline_shutdown_preserves_pending_split_window(isolated, monkeypatch):
    stopping = Event()
    start = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    captures = [isolated / f"capture-{i}.json" for i in range(2)]
    for i, path in enumerate(captures):
        path.write_text(json.dumps({"window_meta": {"app_name": "Notes", "title": f"SOURCE_{i}"}}))

    def convert(_cfg, _stage, *, messages, **_kwargs):
        prompt = messages[0]["content"]
        if "SOURCE_0" in prompt and "SOURCE_1" in prompt:
            raise llama_cpp.InputTooLong
        assert "SOURCE_0" in prompt
        stopping.set()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"entries":["[Notes] read"]}'))])

    monkeypatch.setattr(llm, "call_llm", convert)
    with fts.cursor() as conn:
        with pytest.raises(llama_cpp.RouteError, match="shutdown requested"):
            aggregator.produce_block_for_window(
                _config(), conn, start=start, end=end,
                capture_index=SimpleNamespace(between=lambda *_: captures), stopping=stopping,
            )
        assert not timeline_store.has_window(conn, start, end)


def test_compact_rejects_merging_different_facts(isolated, monkeypatch):
    cfg = _config()
    name = "topic-test.md"
    with fts.cursor() as conn:
        entries.create_file(conn, name=name, description="Synthetic", tags=["sample"])
        first = entries.append_entry(conn, name=name, content="蓝色，十七。", tags=["sample"])
        entries.append_entry(conn, name=name, content="蓝色，十七。", tags=["sample"])
        other = entries.append_entry(conn, name=name, content="紫色，十一。", tags=["sample"])
        path = files.memory_path(name)
        baseline = path.read_bytes()
        payload = json.dumps({"groups": [[first, other]]})
        choice = SimpleNamespace(message=SimpleNamespace(content=payload))
        monkeypatch.setattr(llm, "call_llm", lambda *_a, **_kw: SimpleNamespace(choices=[choice]))
        assert not compact.compact_file(cfg, conn, name=name).accepted
        assert path.read_bytes() == baseline
        assert conn.execute("SELECT count(*) FROM entries WHERE path=?", (name,)).fetchone()[0] == 3


def test_classifier_restarts_at_uncommitted_source_batch(isolated, monkeypatch):
    cfg = _config()
    name = "event-2026-12-08.md"
    session_id = "sess_0123456789ab"
    attempts = []
    fail_second = True

    def run(_cfg, _conn, *, context, **_kwargs):
        sources = [mark for mark in ("FIRST_SOURCE", "SECOND_SOURCE") if mark in context]
        if len(sources) == 2:
            raise llama_cpp.InputTooLong
        attempts.extend(sources)
        return classifier.ClassifyResult(session_id, committed=not (fail_second and sources == ["SECOND_SOURCE"]))

    monkeypatch.setattr(classifier, "_run_tool_loop", run)
    with fts.cursor() as conn:
        entries.create_file(conn, name=name, description="Synthetic", tags=["event"])
        for mark in ("FIRST_SOURCE", "SECOND_SOURCE"):
            entries.append_entry(conn, name=name, content=mark + " extensive evidence" * 1000,
                                 tags=[f"sid:{session_id}"])
    first = classifier.classify_after_reduce(cfg, session_id=session_id, event_daily_path=name)
    assert not first.committed and attempts == ["FIRST_SOURCE", "SECOND_SOURCE"]
    fail_second = False
    second = classifier.classify_after_reduce(cfg, session_id=session_id, event_daily_path=name)
    assert second.committed and attempts == ["FIRST_SOURCE", "SECOND_SOURCE", "SECOND_SOURCE"]


def test_repeated_capture_reference_keeps_time_and_full_evidence_in_each_split(tmp_path,monkeypatch):
    monkeypatch.setenv("OPENCHRONICLE_ROOT",str(tmp_path))
    paths.ensure_dirs()
    t=datetime(2026,12,8,19,50,tzinfo=UTC)
    source=[]
    for i in range(3):
        ts=t+timedelta(seconds=2*i)
        d={"timestamp":ts.isoformat(),"visible_text":"MATCHING_DETAIL",
           "url":"https://example.invalid/"+("same" if i<2 else "other"),
           "window_meta":{"app_name":"Notes","title":"Work"},
           "focused_element":{"role":"AXTextArea","is_editable":True,"value":"完整原文"}}
        path=tmp_path/f"{i}.json"
        path.write_text(json.dumps(d,ensure_ascii=False))
        source.append(path)

    prompts=[]
    def reply(_cfg,_stage,*,messages,**_kw):
        text=messages[0]["content"]
        prompts.append(text)
        if "[19:50:02]" in text and "[19:50:00]" in text:
            assert text.count("MATCHING_DETAIL")==2
            assert "2. [19:50:02] Notes (content identical to snapshot 1)" in text
            raise llama_cpp.InputTooLong
        assert "content identical to snapshot" not in text
        assert "MATCHING_DETAIL" in text
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"entries":["[Notes] worked"]}'))])
    monkeypatch.setattr(llm,"call_llm",reply)
    with fts.cursor() as conn:
        block=aggregator.produce_block_for_window(
            _config(),conn,start=t,end=t+timedelta(minutes=1),
            capture_index=SimpleNamespace(between=lambda *_:source),
        )
    assert block.capture_count==3 and len(prompts)==3
    assert "https://example.invalid/same" in "\n".join(block.entries)
    assert "https://example.invalid/other" in "\n".join(block.entries)
    assert "完整原文" in "\n".join(block.entries)
    assert load_prompt("timeline_block.md").index("Authorship guard") < load_prompt("timeline_block.md").index("{start_time}")

def test_terminal_retry_is_bounded_and_resumes_after_timeline_catches_up(tmp_path,monkeypatch):
    monkeypatch.setenv("OPENCHRONICLE_ROOT",str(tmp_path))
    paths.ensure_dirs()
    conf=_config()
    with fts.cursor() as conn:
        timeline_store.set_scan_end(conn,session_tick.datetime.now().astimezone()-timedelta(hours=2))
    assert not session_tick._defer_backlog_retry(conf,60)
    conf.session.backlog_retry_interval_minutes=30
    assert session_tick._defer_backlog_retry(conf,60)
    assert not session_tick._defer_backlog_retry(conf,1800)
    with fts.cursor() as conn:
        timeline_store.set_scan_end(conn,session_tick.datetime.now().astimezone()-timedelta(minutes=15))
    assert not session_tick._defer_backlog_retry(conf,60)


def test_classifier_llama_preserves_kv_prefix_in_final_three_rounds(isolated, monkeypatch):
    from openchronicle.writer import tools as tools_mod

    cfg = _config()
    cfg.writer.max_tool_iterations = 5
    seen: list[tuple[list[dict], list[dict], object]] = []

    def _call(name: str, args: dict, cid: str):
        fn = SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False))
        return SimpleNamespace(id=cid, function=fn)

    def _reply(calls: list):
        msg = SimpleNamespace(content=None, tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")])

    def fake_call_llm(_cfg, stage, *, messages, tools=None, tool_choice="auto", **_kwargs):
        assert stage == "classifier"
        # Snapshot copies so subsequent appends cannot mask mutations.
        seen.append(([dict(m) for m in messages], list(tools or []), tool_choice))
        r = len(seen)
        if r <= 3:
            return _reply([_call("search_memory", {"query": f"q{r}"}, f"c{r}")])
        if r == 4:
            # Remaining == 2: read_memory must still be rejected by dispatcher, append succeeds.
            return _reply([
                _call("read_memory", {"path": "user-preferences.md"}, "c4_read"),
                _call("append", {
                    "path": "user-preferences.md",
                    "content": "KV prefix stayed frozen.",
                    "tags": ["test"],
                }, "c4_write"),
            ])
        return _reply([_call("commit", {"summary": "done"}, "c5")])

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    with fts.cursor() as conn:
        entries.write_preset_files(conn)
        result = classifier._run_tool_loop(
            cfg, conn, session_id="sess_kvprefix01", event_daily_path="event-2026-12-19.md", context="ctx",
        )

    assert result.committed is True
    assert len(seen) == 5
    first_system = seen[0][0][0]
    for idx, (msgs, tools, choice) in enumerate(seen):
        assert msgs[0] == first_system
        assert tools == tools_mod.CLASSIFIER_TOOL_SCHEMAS
        if idx > 0:
            prev_msgs = seen[idx - 1][0]
            assert msgs[: len(prev_msgs)] == prev_msgs
        if idx < 4:
            assert choice == "required"
        else:
            assert choice == {"type": "function", "function": {"name": "commit"}}
    # Round 4's read_memory call must have been blocked by allowed_tools enforcement.
    round5_tools = [m for m in seen[4][0] if m["role"] == "tool" and m.get("tool_call_id") == "c4_read"]
    assert len(round5_tools) == 1
    assert "unavailable" in round5_tools[0]["content"].lower() or "error" in round5_tools[0]["content"].lower()


def test_exact_duplicates_keep_the_first_reference_and_union_of_tags(isolated, monkeypatch):
    cfg = _config()
    name = "topic-dedup.md"
    with fts.cursor() as conn:
        entries.create_file(conn, name=name, description="Synthetic", tags=["shared"])
        first = entries.append_entry(conn, name=name, content="保留 verbatim URL", tags=["shared", "one"])
        second = entries.append_entry(conn, name=name, content="保留 verbatim URL", tags=["shared", "two"])
        other = entries.append_entry(conn, name=name, content="保留 verbatim URL", tags=["different"])
        path = files.memory_path(name)
        original = path.read_text()
        payload = json.dumps({"groups": [[second, first]]})
        choice = SimpleNamespace(message=SimpleNamespace(content=payload))
        monkeypatch.setattr(llm, "call_llm", lambda *_a, **_kw: SimpleNamespace(choices=[choice]))
        candidate = compact._compact_duplicates(cfg, original)
        assert path.read_text() == original
        remaining = {e.id: e for e in files._parse_entries(candidate)}
        assert set(remaining) == {first, other}
        assert set(remaining[first].tags) == {"one", "two", "shared"}
        assert remaining[first].body == remaining[other].body == "保留 verbatim URL"
