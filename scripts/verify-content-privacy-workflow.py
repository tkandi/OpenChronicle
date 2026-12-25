#!/usr/bin/env python3
"""Synthetic capture -> timeline -> reducer -> classifier -> MCP round trip.

The privacy detector is real. Cloud LLM calls are intercepted at the network
boundary; deterministic responses exercise both outgoing and incoming filters.
No production records are read or modified.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openchronicle import content_privacy as privacy
from openchronicle import paths, privacy_pending
from openchronicle.capture import scheduler
from openchronicle.config import CaptureConfig, Config, ModelConfig
from openchronicle.mcp.server import build_server
from openchronicle.session import store as session_store
from openchronicle.session import tick as session_tick
from openchronicle.store import fts
from openchronicle.timeline import store as timeline_store
from openchronicle.timeline import tick
from openchronicle.writer import session_reducer


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True, content_privacy_endpoint=args.endpoint),
                 models={stage: ModelConfig(model="test-" + stage) for stage in ("timeline", "reducer", "classifier")})
    token_file = privacy.remote_token_path()
    private_values = ["Alice Morgan", "alice@example.org", "Synthetic-Workflow-Token-443"]
    calls: Counter = Counter()
    model_text = "Reviewed the synthetic plan with Alice Morgan. Email alice@example.org. password=Synthetic-Workflow-Token-443"

    def completion(**kwargs):
        wire = json.dumps(kwargs["messages"], ensure_ascii=False)
        assert all(value not in wire for value in private_values), "Unfiltered outbound value"
        stage = kwargs["model"].removeprefix("test-")
        calls[stage] += 1
        tool_calls = None
        if stage == "timeline":
            content = json.dumps({"entries": ["[Notes] " + model_text]})
        elif stage == "reducer":
            content = json.dumps({"summary": model_text, "sub_tasks": ["[10:00-10:05, Notes] " + model_text]})
        elif stage == "classifier":
            content = None
            definitions = [
                ("create", {"path": "person-Alice Morgan.md", "description": "Synthetic colleague Alice Morgan", "tags": ["synthetic"]}),
                ("append", {"path": "person-Alice Morgan.md", "content": model_text, "tags": ["synthetic"]}),
                ("commit", {"summary": "Saved synthetic memory of Alice Morgan"}),
            ]
            tool_calls = [SimpleNamespace(id=f"call_{i}", function=SimpleNamespace(name=name, arguments=json.dumps(data)))
                          for i, (name, data) in enumerate(definitions)]
        else:
            raise AssertionError("Unexpected LLM stage")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))])

    report = {"synthetic_only": True, "real_privacy_detector": True, "external_llm_replaced_by_boundary_spy": True}
    with (tempfile.TemporaryDirectory(prefix="oc-privacy-workflow-") as root,
          patch.dict(os.environ, OPENCHRONICLE_ROOT=root),
          patch.object(privacy, "remote_token_path", lambda: token_file),
          patch("litellm.completion", completion)):
        paths.ensure_dirs()
        paths.config_file().write_text("[capture]\ncontent_privacy_enabled=true\ncontent_privacy_endpoint=" + json.dumps(args.endpoint) + "\n")
        now = datetime.now().astimezone()
        start = timeline_store.floor_to_window(now, cfg.timeline.window_minutes) - timedelta(minutes=cfg.timeline.window_minutes)
        end = start + timedelta(minutes=cfg.timeline.window_minutes)
        privacy_pending.stage({"timestamp": (start + timedelta(seconds=1)).isoformat(),
            "window_meta": {"app_name": "Notes", "title": "Meeting with Alice Morgan"},
            "visible_text": model_text, "ax_tree": {"raw": "raw private tree"},
            "screenshot": {"image_base64": "uninspected-pixels"}}, cfg)
        written = []
        for attempt in range(3):
            report["capture_inspection_attempts"] = attempt + 1
            written.extend(privacy_pending.drain(cfg, scheduler._write_capture))
            if written:
                break
            time.sleep(16)  # Match the real queue's backoff under shared GPU load.
        assert len(written) == 1
        assert tick.tick_now(cfg) == 1
        reduced = session_reducer.reduce_session(cfg, session_id="synthetic_privacy_workflow", start_time=start, end_time=end)
        assert reduced.succeeded and reduced.written
        for _ in range(3):
            session_tick.classify_reduced(cfg, reduced)
            with fts.cursor() as conn:
                classified = session_store.get_by_id(conn, "synthetic_privacy_workflow")
            if classified.classified_end is not None and classified.last_error != session_store.CLASSIFICATION_PENDING:
                break
            time.sleep(1)
        assert classified.classified_end is not None and classified.last_error != session_store.CLASSIFICATION_PENDING, "Classification did not commit"
        names = [p.name for p in paths.memory_dir().glob("person-*.md")]
        assert len(names) == 1 and "PRIVATE_PERSON" in names[0]
        server = build_server(cfg)
        read = asyncio.run(server.call_tool("read_memory", {"path": names[0]}))
        assert "Reviewed the synthetic plan" in str(read), "New alias memory was not readable"
        searched = asyncio.run(server.call_tool("search", {"query": "synthetic", "paths": [names[0]]}))
        assert "Reviewed the synthetic plan" in str(searched), "Alias path search failed"
        for value in private_values:
            assert value not in str(read) + str(searched)
            assert all(value not in p.read_text() for p in paths.memory_dir().glob("*.md"))
            assert all(value not in p.read_text() for p in paths.capture_buffer_dir().glob("*.json"))
        with fts.cursor() as conn:
            row = conn.execute("SELECT status FROM sessions WHERE id='synthetic_privacy_workflow'").fetchone()
            assert row[0] == "reduced"
        report.update(capture_queue=True, timeline=True, reducer=True, classifier=True,
                      new_alias_memory_read=True, alias_scoped_search=True,
                      outbound_and_response_filters=True, llm_stages=dict(calls))
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
