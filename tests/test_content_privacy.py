from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from openchronicle import content_privacy as privacy
from openchronicle import paths
from openchronicle.capture import scheduler
from openchronicle.config import CaptureConfig, Config
from openchronicle.mcp import server as mcp_server
from openchronicle.session import store as session_store
from openchronicle.store import entries, fts
from openchronicle.timeline import aggregator
from openchronicle.timeline import store as timeline_store
from openchronicle.writer import llm, session_reducer


@pytest.fixture
def privacy_cfg(ac_root, monkeypatch):
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True))
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled = true\n")
    def detect(request, timeout):
        if request["op"] == "health":
            return {"ok": True, "model": "test", "revision": "test", "device": "cpu"}
        text = request["text"]
        spans = []
        start = 0
        while (start := text.find("Alice Example", start)) >= 0:
            spans.append({"start": start, "end": start + len("Alice Example"), "label": "private_person"})
            start += len("Alice Example")
        return {"ok": True, "spans": spans, "sha256": hashlib.sha256(text.encode()).hexdigest()}
    monkeypatch.setattr(privacy, "_rpc", detect)
    return cfg


def test_rules_and_model_preserve_context_and_encrypt_aliases(privacy_cfg, ac_root):
    raw = {"title": "Meeting with Alice Example", "text": "Alice Example: email alice@example.invalid; password=sample-credential-9988", "timestamp": "2026-10-08T12:00:00+08:00"}
    result = privacy.sanitize_payload(raw, privacy_cfg)
    encoded = json.dumps(result)
    assert "Alice Example" not in encoded
    assert "alice@example.invalid" not in encoded
    assert "sample-credential-9988" not in encoded
    assert "Meeting with" in encoded
    assert result["timestamp"] == raw["timestamp"]
    alias = privacy.ALIAS_RE.search(result["title"])[0]
    assert alias in result["text"]
    assert privacy.restore_handles(alias) == "Alice Example"
    assert privacy._known_spans("Alice Example") == [(0, 13, "private_person")]
    assert privacy.sanitize_payload(result, privacy_cfg) == result
    assert raw["title"] == "Meeting with Alice Example"
    vault = ac_root / "private" / "content-privacy" / "aliases.sqlite3"
    assert b"Alice Example" not in vault.read_bytes()
    assert b"sample-credential-9988" not in vault.read_bytes()
    assert vault.stat().st_mode & 0o077 == 0


def test_capture_boundary_cleans_before_json_and_fts(privacy_cfg):
    raw = {"timestamp": "2026-10-08T12:00:00+08:00", "window_meta": {"title": "Alice Example", "app_name": "Notes"},
           "focused_element": {"value": "password=sample-credential-9988"}, "visible_text": "Contact alice@example.invalid",
           "ax_tree": {"value": "raw-private-tree"}, "screenshot": {"image_base64": "uninspected"}}
    saved = scheduler._write_capture(raw)
    data = json.loads(saved.read_text())
    assert "ax_tree" not in data and "screenshot" not in data
    for value in ("Alice Example", "alice@example.invalid", "sample-credential-9988", "raw-private-tree"):
        assert value not in saved.read_text()
    with fts.cursor() as conn:
        values = str([tuple(row) for row in conn.execute("SELECT * FROM captures")])
    assert "sample-credential-9988" not in values
    assert "alice@example.invalid" not in values


def test_nested_credentials_numeric_values_and_keys(privacy_cfg):
    key = "sk-" + "Z" * 30
    result = privacy.sanitize_payload({"text": "same-value", "password": "same-value",
        "nested": {key: "value"}, "mobile": 13800138000, "width": 1920}, privacy_cfg)
    assert result["password"] == "[SECRET]" and result["text"] == "[SECRET]"
    assert key not in json.dumps(result)
    assert "13800138000" not in json.dumps(result)
    assert result["width"] == 1920


def test_capture_failure_never_persists_or_indexes(privacy_cfg, monkeypatch):
    def unavailable(*_):
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(privacy, "_rpc", unavailable)
    with pytest.raises(privacy.PrivacyBlocked):
        scheduler._write_capture({"timestamp": "2026-10-08T12:00:00+08:00", "visible_text": "private content"})
    assert list(paths.capture_buffer_dir().glob("*.json")) == []


@pytest.mark.parametrize("reply", [
    {"sha256": "wrong", "spans": []},
    {"spans": [{"start": -1, "end": 5, "label": "secret"}]},
    {"spans": [{"start": 0, "end": 1000, "label": "secret"}]},
    {"spans": [{"start": True, "end": 5, "label": "secret"}]},
    {"spans": [{"start": 0, "end": 5, "label": "unknown"}]},
])
def test_invalid_detector_response_never_passes_original(privacy_cfg, monkeypatch, reply):
    def bad(request, timeout):
        return {"ok": True, "sha256": hashlib.sha256(request["text"].encode()).hexdigest(), **reply}
    monkeypatch.setattr(privacy, "_rpc", bad)
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.sanitize_payload("sample private content", privacy_cfg)


def test_llm_request_and_result_are_both_filtered(privacy_cfg, monkeypatch):
    import litellm
    sent = []
    def completion(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="Alice Example uses alice@example.invalid", tool_calls=None))])
    monkeypatch.setattr(litellm, "completion", completion)
    result = llm.call_llm(privacy_cfg, "classifier", messages=[
        {"role": "user", "content": "Alice Example uses password=sample-credential-9988"},
        {"role": "tool", "tool_call_id": "call_123", "content": "old record alice@example.invalid"}])
    request = json.dumps(sent)
    assert "sample-credential-9988" not in request and "alice@example.invalid" not in request
    assert sent[0]["messages"][1]["tool_call_id"] == "call_123"
    assert "Alice Example" not in result.choices[0].message.content


def test_no_network_call_if_privacy_unavailable(privacy_cfg, monkeypatch):
    import litellm
    def failed(*args):
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(privacy, "_rpc", failed)
    monkeypatch.setattr(litellm, "completion", lambda **kwargs: pytest.fail("external call occurred"))
    with pytest.raises(privacy.PrivacyBlocked):
        llm.call_llm(privacy_cfg, "timeline", messages=[{"role": "user", "content": "private input"}])


def test_multimodal_llm_payload_fails_closed(privacy_cfg):
    with pytest.raises(privacy.PrivacyBlocked, match="image_not_inspected"):
        privacy.sanitize_messages([{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}}]}], privacy_cfg)


def test_mcp_legacy_read_filtered_and_handles_still_work(privacy_cfg):
    with fts.cursor() as conn:
        entries.create_file(conn, name="person-Alice Example.md", description="Alice Example", tags=[])
        entries.append_entry(conn, name="person-Alice Example.md", content="Contact alice@example.invalid", tags=[])
    server = mcp_server.build_server(privacy_cfg)
    result = asyncio.run(server.call_tool("list_memories", {}))
    rendered = str(result)
    assert "Alice Example" not in rendered
    alias = privacy.sanitize_payload("person-Alice Example.md", privacy_cfg)
    detail = asyncio.run(server.call_tool("read_memory", {"path": alias}))
    assert "alice@example.invalid" not in str(detail)
    assert "PRIVATE_EMAIL" in str(detail)


def test_mcp_images_are_never_returned(privacy_cfg, monkeypatch):
    monkeypatch.setattr(mcp_server.captures_mod, "read_recent_capture", lambda **kw: {
        "visible_text": "Alice Example", "screenshot_b64": "private-pixels", "screenshots": [{"image_base64": "more-pixels"}]})
    server = mcp_server.build_server(privacy_cfg)
    result = asyncio.run(server.call_tool("read_recent_capture", {"include_screenshot": True}))
    assert "private-pixels" not in str(result) and "more-pixels" not in str(result)
    assert "PRIVATE_PERSON" in str(result)


def test_timeline_privacy_failure_does_not_advance_watermark(privacy_cfg, monkeypatch):
    start = datetime(2026, 10, 8, 12, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    p = paths.capture_buffer_dir() / "2026-10-08T12-00-00p00-00.json"
    p.write_text(json.dumps({"timestamp": start.isoformat(), "visible_text": "legacy private content"}))
    def blocked(*args, **kwargs):
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(llm, "call_llm", blocked)
    with fts.cursor() as conn:
        with pytest.raises(privacy.PrivacyBlocked):
            aggregator.produce_block_for_window(privacy_cfg, conn, start=start, end=end)
        assert timeline_store.get_latest_end(conn) is None
    assert p.exists()


def test_reducer_privacy_failure_never_exhausts_into_completion(privacy_cfg, monkeypatch):
    start = datetime(2026, 10, 8, 12, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    with fts.cursor() as conn:
        timeline_store.insert(conn, timeline_store.TimelineBlock(start_time=start, end_time=end,
            timezone="UTC", entries=["legacy private content"], apps_used=["Notes"], capture_count=1))
        session_store.insert(conn, session_store.SessionRow(id="pending", start_time=start, end_time=end,
            status="failed", retry_count=100))
    def blocked(*args, **kwargs):
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(llm, "call_llm", blocked)
    result = session_reducer.reduce_session(privacy_cfg, session_id="pending", start_time=start, end_time=end)
    assert not result.written
    with fts.cursor() as conn:
        state = session_store.get_by_id(conn, "pending")
        assert state.status == "failed" and state.flush_end is None
        assert state.retry_count == 100
    assert not list(paths.memory_dir().glob("*.md"))


def _worker_module():
    path = Path(__file__).parents[1] / "scripts" / "content-privacy-service.py"
    spec = importlib.util.spec_from_file_location("privacy_worker_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_chunk_inspection_covers_every_character_and_preserves_boundary_entity():
    worker = _worker_module()
    text = "x" * 3067 + "Alice Example" + "\n" + "safe line\n" * 1000
    ranges = list(worker.core_ranges(text))
    assert ranges[0][0] == 0 and ranges[-1][1] == len(text)
    assert all(a[1] == b[0] for a, b in zip(ranges, ranges[1:], strict=False))
    calls = []
    class Detector:
        def redact(self, window):
            calls.append(window)
            start = window.find("Alice Example")
            spans = [] if start < 0 else [SimpleNamespace(start=start, end=start + 13, label="private_person")]
            return SimpleNamespace(text=window, warning=None, detected_spans=spans)
    cache = OrderedDict()
    expected = [{"start": 3067, "end": 3080, "label": "private_person"}]
    assert worker.detect_chunks(Detector(), text, cache) == expected
    count = len(calls)
    assert worker.detect_chunks(Detector(), text, cache) == expected
    assert len(calls) == count
    assert all(isinstance(key, str) and len(key) == 64 for key in cache)
    with pytest.raises(TimeoutError):
        worker.detect_chunks(Detector(), text, cache, budget=-1)


def test_filename_rule_and_known_entities_cover_model_misses(privacy_cfg, monkeypatch):
    def empty(request, timeout):
        return {"ok": True, "spans": [], "sha256": hashlib.sha256(request["text"].encode()).hexdigest()}
    monkeypatch.setattr(privacy, "_rpc", empty)
    safe = privacy.sanitize_payload({"path": "person-Alice Morgan.md", "description": "Alice Morgan"}, privacy_cfg)
    assert "Alice Morgan" not in json.dumps(safe)
    alias = privacy.ALIAS_RE.search(safe["description"])[0]
    assert privacy.sanitize_payload("Alice Morgan", privacy_cfg) == alias
    privacy._alias("private_person", "title")
    result = privacy.sanitize_payload({"title": "title"}, privacy_cfg)
    assert list(result) == ["title"]
    assert result["title"] != "title"


def test_mcp_lookup_exception_cannot_echo_restored_identity(privacy_cfg, monkeypatch):
    def failed(*args, **kwargs):
        raise ValueError("lookup failed for Alice Morgan")
    monkeypatch.setattr(mcp_server, "_read_memory", failed)
    server = mcp_server.build_server(privacy_cfg)
    result = asyncio.run(server.call_tool("read_memory", {"path": "person-anyone.md"}))
    assert "Alice Morgan" not in str(result)
    assert "local memory lookup failed" in str(result)
