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
