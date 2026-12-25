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
from openchronicle import privacy_pending as pending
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
    def detect(request, timeout, cfg=None):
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
    def bad(request, timeout, cfg=None):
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


def test_prefilter_hides_rules_known_people_and_repeated_structured_secret_before_rpc(privacy_cfg, monkeypatch):
    privacy._alias("private_person", "Alice Example")
    requests = []
    def inspect(request, timeout, cfg=None):
        text = request["text"]
        requests.append(text)
        return {"spans": [], "sha256": hashlib.sha256(text.encode()).hexdigest()}
    monkeypatch.setattr(privacy, "_rpc", inspect)
    result = privacy.sanitize_payload({"password": "short🧪secret", "text":
        "😀 Alice Example repeats short🧪secret; alice@example.invalid 13800138000\npublic notes"}, privacy_cfg)
    assert requests
    for secret in ("Alice Example", "short🧪secret", "alice@example.invalid", "13800138000"):
        assert secret not in requests[0] and secret not in json.dumps(result, ensure_ascii=False)
    assert "😀" in requests[0] and "public notes" in requests[0]


_QUALITY_CASES = json.loads((Path(__file__).parent / "fixtures/privacy_quality_cases.json").read_text())
_HOLDOUT_CASES = json.loads((Path(__file__).parent / "fixtures/privacy_quality_holdout.json").read_text())


@pytest.mark.parametrize("case", [c for c in _QUALITY_CASES + _HOLDOUT_CASES if c.get("local_required")], ids=lambda c: c["id"])
def test_credentials_and_known_formats_are_fully_masked_before_transport(privacy_cfg, monkeypatch, case):
    captured = {}
    original_detect = privacy._detect
    def traced(text, *args, **kwargs):
        captured["source"] = text
        rows = original_detect(text, *args, **kwargs)
        captured["spans"] = rows
        return rows
    def no_model_recognition(request, timeout, cfg=None):
        captured["wire"] = request["text"]
        return {"spans": [], "sha256": hashlib.sha256(request["text"].encode()).hexdigest()}
    monkeypatch.setattr(privacy, "_detect", traced)
    monkeypatch.setattr(privacy, "_rpc", no_model_recognition)
    privacy.sanitize_payload(case["payload"], privacy_cfg)
    for value in case["sensitive"]:
        start = captured["source"].index(value)
        positions = {start+i for i, c in enumerate(value) if c.isalnum()}
        assert all(captured["wire"][i].isspace() for i in positions)
        if case["group"] == "credential":
            secret_positions = {i for a, b, label in captured["spans"] if label == "secret" for i in range(a, b)}
            assert positions <= secret_positions


def test_cached_detection_is_available_while_gpu_is_busy():
    spec = importlib.util.spec_from_file_location("privacy_service_cache", Path(__file__).parents[1] / "scripts/content-privacy-service.py")
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)
    model = SimpleNamespace(redact=lambda text: SimpleNamespace(text=text, warning=None, detected_spans=[]))
    detector = service.Detector(model, {"model": "synthetic"}, lock_wait=0.01)
    raw = json.dumps({"op": "detect", "text": "Already inspected public text"})
    assert detector.inspect(raw)["ok"] is True
    with detector.model_lock:
        assert detector.inspect(raw)["ok"] is True
        blocked = detector.inspect(json.dumps({"op": "detect", "text": "A different uncached text"}))
        assert blocked["ok"] is False and blocked["error"] == "detector_busy"
        health = detector.inspect('{"op":"health"}')
        assert health["metrics"]["cache_hits"] == 1 and health["metrics"]["busy"] == 1


def test_file_templates_and_globs_are_not_person_names():
    assert privacy.rule_spans("Use person-*.md or person-{name}.md or person-?.md") == []


def test_fullwidth_secret_field_names_cover_numeric_and_string_values(privacy_cfg):
    result = privacy.sanitize_payload({"ＰＩＮ": 7319, "ＰＡＳＳＷＯＲＤ": "synthetic quoted secret"}, privacy_cfg)
    assert result["ＰＩＮ"] == "[SECRET]" and result["ＰＡＳＳＷＯＲＤ"] == "[SECRET]"


def test_new_alias_files_read_search_and_tags_keep_literal_handles(privacy_cfg):
    alias = privacy._alias("private_person", "Alice Example")
    name = f"person-{alias}.md"
    with fts.cursor() as conn:
        # Both formats can coexist. A literal existing handle must win.
        for path, body in ((name, "New synthetic entry"), ("person-Alice Example.md", "Legacy synthetic entry")):
            entries.create_file(conn, name=path, description="Synthetic", tags=[alias])
            entries.append_entry(conn, name=path, content=body, tags=[alias])
        found = mcp_server._read_memory(conn, path=name, tags=["Alice Example"])
        assert found["entries"][0]["body"] == "New synthetic entry"
        hits = mcp_server._search(conn, query="synthetic", paths=[name])["results"]
        assert len(hits) == 1 and hits[0]["path"] == name
        assert privacy.resolve_memory_path(name) == name
    server = mcp_server.build_server(privacy_cfg)
    result = asyncio.run(server.call_tool("read_memory", {"path": name, "tags": [alias]}))
    assert "New synthetic entry" in str(result) and "Alice Example" not in str(result)


def test_alias_capture_filters_match_new_and_legacy_values(privacy_cfg):
    from openchronicle.mcp import captures
    alias = privacy._alias("private_person", "Alice Example")
    data = {"window_meta": {"app_name": alias, "title": "Meeting with " + alias}}
    assert captures._matches(data, "Alice Example", "Alice Example")
    assert captures._matches(data, alias, alias)
    with fts.cursor() as conn:
        for i, app in enumerate(["Alice Example", alias]):
            fts.insert_capture(conn, id=f"capture-{i}", timestamp="2026-10-09T01:00:00+08:00", app_name=app,
                bundle_id="synthetic", window_title="", focused_role="", focused_value="",
                visible_text="Synthetic search marker", url="")
        for selector in [alias, "Alice Example"]:
            assert len(fts.search_captures(conn, query="Synthetic", app_name=selector)) == 2
            assert len(fts.recent_captures(conn, app_name=selector)) == 2


def _queued(now, text="Alice Example private narrative"):
    return {"timestamp": now.isoformat(), "visible_text": text,
            "window_meta": {"app_name": "Notes", "title": "Private notes"},
            "screenshot": {"image_base64": "uninspected-pixels"}, "ax_tree": {"raw": "hidden tree"}}


def test_queue_is_encrypted_and_replays_original_times_in_order(privacy_cfg, monkeypatch, ac_root):
    inspect = privacy._rpc
    now = datetime.now(UTC) - timedelta(minutes=2)
    later = pending.stage(_queued(now + timedelta(seconds=10)), privacy_cfg)
    earlier = pending.stage(_queued(now, "Alice Example password=synthetic-secret-42"), privacy_cfg)
    with pending._db() as conn:
        rows = conn.execute("SELECT payload FROM pending").fetchall()
    cipher, _ = pending._crypto()
    for (blob,) in rows:
        assert b"Alice Example" not in blob
        raw = cipher.decrypt(blob)
        assert b"synthetic-secret-42" not in raw and b"uninspected-pixels" not in raw
        assert b"hidden tree" not in raw
    def offline(*args):
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(privacy, "_rpc", offline)
    assert pending.drain(privacy_cfg, scheduler._write_capture) == []
    assert not list(paths.capture_buffer_dir().glob("*.json"))
    assert pending.stats()["count"] == 2
    with pytest.raises(privacy.PrivacyBlocked):
        pending.assert_ready_before(now + timedelta(minutes=1))
    monkeypatch.setattr(privacy, "_rpc", inspect)
    pending._RETRY_AT.clear()
    written = pending.drain(privacy_cfg, scheduler._write_capture)
    assert [json.loads(p.read_text())["timestamp"] for p in written] == [earlier.timestamp, later.timestamp]
    assert all("Alice Example" not in p.read_text() for p in written)
    assert pending.stats()["count"] == 0
    assert pending.drain(privacy_cfg, scheduler._write_capture) == []


def test_queue_retries_after_write_before_ack_without_duplicate_fts(privacy_cfg, monkeypatch):
    now = datetime.now(UTC)
    pending.stage(_queued(now), privacy_cfg)
    def interrupted_write(safe):
        scheduler._write_capture(safe)
        raise OSError("simulated interrupted acknowledgment")
    pending.drain(privacy_cfg, interrupted_write)
    assert pending.stats()["count"] == 1
    pending.drain(privacy_cfg, scheduler._write_capture)
    assert pending.stats()["count"] == 0
    assert len(list(paths.capture_buffer_dir().glob("*.json"))) == 1
    with fts.cursor() as conn:
        assert conn.execute("SELECT count(*) FROM captures").fetchone()[0] == 1


def test_queue_bounds_expiry_and_loss_counters(privacy_cfg, monkeypatch):
    monkeypatch.setattr(pending, "MAX_ITEMS", 2)
    now = datetime.now(UTC)
    for i in range(3):
        pending.stage(_queued(now - timedelta(seconds=i)), privacy_cfg)
    assert pending.stats()["count"] == 2 and pending.stats()["evicted"] == 1
    monkeypatch.setattr(pending.time, "time", lambda: now.timestamp() + pending.TTL_SECONDS + 10)
    pending.prune(privacy_cfg)
    assert pending.stats()["count"] == 0 and pending.stats()["expired"] == 2


def test_recovered_queue_extends_cold_timeline_lookback(privacy_cfg, monkeypatch):
    from openchronicle.timeline import tick
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    captured = now - timedelta(hours=2)
    pending.stage(_queued(captured), privacy_cfg)
    pending.drain(privacy_cfg, scheduler._write_capture)
    assert pending.stats()["count"] == 0
    with pytest.raises(privacy.PrivacyBlocked):
        pending.assert_ready_before(now, include_recovery=True)
    monkeypatch.setattr(tick, "_now", lambda: now)
    monkeypatch.setattr(llm, "call_llm", lambda *a, **kw: SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content='{"entries":["Synthetic activity"]}', tool_calls=None))]))
    privacy_cfg.timeline.cold_lookback_minutes = 5
    assert tick.tick_now(privacy_cfg) == 1
    assert pending.stats()["recovery_floor"] is None
    with fts.cursor() as conn:
        assert timeline_store.get_latest_end(conn) > captured


def test_buffer_cleanup_cannot_cross_pending_capture(privacy_cfg):
    import os
    now = datetime.now(UTC) - timedelta(minutes=2)
    pending.stage(_queued(now), privacy_cfg)
    later = scheduler._write_capture(_queued(now + timedelta(seconds=10)))
    os.utime(later, (0, 0))
    stats = scheduler.cleanup_buffer(1, (now + timedelta(minutes=10)).isoformat(), max_mb=1)
    assert stats["deleted"] == 0 and later.exists()


def test_capture_dedup_retains_pending_retry_and_recaptures_after_loss(privacy_cfg, monkeypatch):
    now = datetime.now(UTC).replace(microsecond=0)
    stamps = iter([now, now, now + timedelta(seconds=2)])
    monkeypatch.setattr(scheduler, "_build_capture", lambda *a, **kw: pending.stage(_queued(next(stamps)), privacy_cfg))
    runner = scheduler._CaptureRunner(privacy_cfg.capture, SimpleNamespace())
    monkeypatch.setattr(runner, "_replay_pending", lambda: None)
    runner.run({"event_type": "test"})
    runner.run({"event_type": "test"})
    assert pending.stats()["count"] == 1
    pending.discard(runner._last_pending_id)
    runner.run({"event_type": "test"})
    assert pending.stats()["count"] == 1


def test_pending_prevents_empty_timeline_and_session_from_being_marked_done(privacy_cfg, monkeypatch):
    now = datetime.now(UTC) - timedelta(minutes=10)
    pending.stage(_queued(now), privacy_cfg)
    monkeypatch.setattr(llm, "call_llm", lambda *a, **k: pytest.fail("external call"))
    with fts.cursor() as conn:
        with pytest.raises(privacy.PrivacyBlocked):
            aggregator.produce_block_for_window(privacy_cfg, conn, start=now, end=now + timedelta(minutes=5))
        result = session_reducer._reduce_window_locked(privacy_cfg, conn,
            session_id="offline-session", session_start=now, session_end=now + timedelta(minutes=5),
            window_start=now, window_end=now + timedelta(minutes=5), is_final=True)
        assert not result.succeeded
        row = session_store.get_by_id(conn, "offline-session")
        assert row.status == "failed" and row.retry_count == 0 and row.next_retry_at is not None


@pytest.mark.parametrize("endpoint", ["http://itx.example.ts.net/v1/inspect", "https://example.com/v1/inspect",
    "https://itx.example.ts.net/other", "https://user:pass@itx.example.ts.net/v1/inspect"])
def test_remote_refuses_unsafe_endpoints_before_network(privacy_cfg, endpoint):
    privacy_cfg.capture.content_privacy_endpoint = endpoint
    with pytest.raises(privacy.PrivacyBlocked, match="invalid_configuration"):
        privacy._remote_rpc(endpoint, {"op": "health"}, 1)


@pytest.mark.parametrize("change", [{"revision": "wrong"}, {"offset_unit": "utf16"}, {"protocol": "unknown"}])
def test_remote_checks_version_and_offsets_and_bypasses_proxy(privacy_cfg, monkeypatch, change):
    import httpx
    key = privacy.remote_token_path()
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("T" * 43)
    key.chmod(0o600)
    real_client = httpx.Client
    def transport(request):
        assert request.headers["Authorization"] == "Bearer " + "T" * 43
        return httpx.Response(200, json={"ok": True, "model": "openai/privacy-filter",
            "revision": privacy.MODEL_REVISION, "protocol": privacy.WIRE_PROTOCOL,
            "offset_unit": "unicode_codepoint", **change})
    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(transport), **kwargs)
    monkeypatch.setattr(httpx, "Client", client)
    privacy_cfg.capture.content_privacy_endpoint = "https://itx.example.ts.net:8443/v1/inspect"
    with pytest.raises(privacy.PrivacyBlocked, match="invalid_response"):
        privacy._remote_rpc(privacy_cfg.capture.content_privacy_endpoint, {"op": "health"}, 1)


@pytest.mark.parametrize("error", ["detector_busy", "inspection_timeout"])
def test_remote_detection_retries_within_same_deadline(monkeypatch, error):
    remaining_budgets = []
    sleeps = []
    monkeypatch.setattr(privacy.time, "sleep", sleeps.append)

    def request(remaining):
        remaining_budgets.append(remaining)
        if len(remaining_budgets) == 1:
            raise privacy.PrivacyBlocked(error)
        return {"ok": True}

    assert privacy._serialized_remote_detection(request, 5) == {"ok": True}
    assert len(remaining_budgets) == 2
    assert 0 < remaining_budgets[1] <= remaining_budgets[0] <= 5
    assert sleeps == [0.25]


def test_remote_detection_waits_for_slot_and_fails_closed():
    with privacy._REMOTE_DETECT_LOCK:
        with pytest.raises(privacy.PrivacyBlocked, match="inspection_timeout"):
            privacy._serialized_remote_detection(
                lambda _: pytest.fail("sent a concurrent inspection"), 0.01,
            )

    attempts = []

    def invalid_reply(remaining):
        attempts.append(remaining)
        raise privacy.PrivacyBlocked("invalid_response")

    with pytest.raises(privacy.PrivacyBlocked, match="invalid_response"):
        privacy._serialized_remote_detection(invalid_reply, 5)
    assert len(attempts) == 1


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
    def empty(request, timeout, cfg=None):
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


def test_exact_id_and_screenshot_policy_in_mcp(privacy_cfg):
    stamp = "2026-10-08T12:00:00+08:00"
    stem = scheduler._safe_filename(stamp)
    path = paths.capture_buffer_dir() / (stem + ".json")
    path.write_text(json.dumps({"timestamp": stamp, "visible_text": "Alice Example",
                                "screenshot": {"image_base64": "sensitive-pixels"}}))
    with fts.cursor() as conn:
        fts.insert_capture(conn, id=stem, timestamp=stamp, app_name="", bundle_id="", window_title="",
                           focused_role="", focused_value="", visible_text="Alice Example", url="")
    server = mcp_server.build_server(privacy_cfg)
    for present in (True, False):
        if not present:
            path.unlink()
        response = asyncio.run(server.call_tool("read_recent_capture",
                                               {"file_stem": stem, "include_screenshot": True}))
        raw = str(response)
        assert "Alice Example" not in raw and "sensitive-pixels" not in raw
        assert "PRIVATE_PERSON" in raw and stem in raw
        assert "screenshot_available" in raw and "false" in raw.lower()
        assert ("available" if present else "index_only") in raw
        assert ("buffer" if present else "index") in raw
    disguised = privacy.sanitize_payload({"source": "Alice Example", "file_stem": "Alice Example",
                                         "availability": "Alice Example"}, privacy_cfg)
    assert "Alice Example" not in json.dumps(disguised)
