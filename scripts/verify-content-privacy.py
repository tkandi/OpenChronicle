#!/usr/bin/env python3
"""Exercise the real local detector with isolated synthetic capture/FTS/MCP data."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openchronicle import content_privacy as privacy
from openchronicle import paths
from openchronicle.capture import scheduler
from openchronicle.config import CaptureConfig, Config
from openchronicle.mcp.server import build_server
from openchronicle.store import entries, fts
from openchronicle.writer import llm


def main():
    parser = argparse.ArgumentParser()
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--socket", type=Path)
    transport.add_argument("--endpoint")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True,
                                     content_privacy_endpoint=args.endpoint or ""))
    token_file = privacy.remote_token_path()
    if args.socket:
        privacy.socket_path = lambda: args.socket
    if args.endpoint:
        privacy.remote_token_path = lambda: token_file
    for _ in range(60):
        if privacy.status(cfg)["state"] == "ready":
            break
        time.sleep(1)
    else:
        raise RuntimeError("local model was not ready")
    report = {"synthetic_only": True, "worker": privacy.status(cfg)}
    with tempfile.TemporaryDirectory(prefix="oc-privacy-acceptance-") as tmp:
        os.environ["OPENCHRONICLE_ROOT"] = tmp
        paths.ensure_dirs()
        paths.config_file().write_text("[capture]\ncontent_privacy_enabled=true\n"
                                      + "content_privacy_endpoint=" + json.dumps(args.endpoint or "") + "\n")
        secret = "sk-" + "SYNTHETIC_NOT_A_REAL_KEY_" * 2
        raw = {"timestamp": "2026-10-08T12:00:00+08:00",
               "window_meta": {"app_name": "Notes", "title": "Meeting with Alice Morgan"},
               "focused_element": {"role": "AXTextArea", "value": "api_key=" + secret},
               "visible_text": "我的同事叫李明远。请联系手机号13800138000，邮箱alice@example.org。",
               "ax_tree": {"value": secret}, "screenshot": {"image_base64": "synthetic-uninspected-pixels"}}
        saved = scheduler._write_capture(raw)
        stored = saved.read_text()
        for value in (secret, "李明远", "13800138000", "alice@example.org", "Alice Morgan", "synthetic-uninspected-pixels"):
            assert value not in stored, "capture retained a synthetic sensitive value"
        assert json.loads(stored)["timestamp"] == raw["timestamp"]
        with fts.cursor() as conn:
            rows = str([tuple(row) for row in conn.execute("SELECT * FROM captures")])
            assert secret not in rows and "13800138000" not in rows
            entries.create_file(conn, name="person-Alice Morgan.md", description="Alice Morgan", tags=[])
            entries.append_entry(conn, name="person-Alice Morgan.md", content="My email is alice@example.org", tags=[])
        server = build_server(cfg)
        listed = asyncio.run(server.call_tool("list_memories", {}))
        assert "Alice Morgan" not in str(listed), "MCP metadata was not filtered"
        alias = privacy.sanitize_payload("person-Alice Morgan.md", cfg)
        detail = asyncio.run(server.call_tool("read_memory", {"path": alias}))
        assert "alice@example.org" not in str(detail) and "PRIVATE_EMAIL" in str(detail)
        # No external API call: inspect the exact kwargs at the network boundary.
        sent = []
        def completion(**kwargs):
            sent.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=None))])
        with patch("litellm.completion", completion):
            llm.call_llm(cfg, "timeline", messages=[{"role": "user", "content": raw["visible_text"] + " api_key=" + secret}])
        wire = json.dumps(sent)
        assert secret not in wire and "13800138000" not in wire and "李明远" not in wire
        report["boundaries"] = {"capture": True, "fts": True, "mcp": True,
                                "alias_lookup": True, "llm_request": True, "images_omitted": True}
        body = "".join(f"Module {i}: SQLite index check passed. 下一步验证源码与测试结果。\n" for i in range(170))
        body += "My colleague Alice Morgan will call tomorrow."
        timings = []
        for name, text in (("first_request", body), ("repeated_request", body), ("edited_request", body.replace("Module 5:", "Module 5a:"))):
            started = time.monotonic()
            for attempt in range(3):
                try:
                    result = privacy._rpc({"op": "detect", "text": text}, 30)
                    break
                except privacy.PrivacyBlocked:
                    if attempt == 2:
                        raise
            start = text.index("Alice Morgan")
            covered = set()
            for span in result["spans"]:
                covered.update(range(span["start"], span["end"]))
            assert set(range(start, start + len("Alice Morgan"))) <= covered
            timings.append({"case": name, "characters": len(text), "seconds": round(time.monotonic() - started, 4),
                            "attempts": attempt + 1, "spans": len(result["spans"])})
            print(json.dumps(timings[-1]), flush=True)
        report["cache"] = timings
        report["cache_note"] = "The script does not reset the worker cache; restart the worker before measuring a cold cache."
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
