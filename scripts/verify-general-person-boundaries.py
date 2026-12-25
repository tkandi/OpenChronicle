#!/usr/bin/env python3
"""Live OPF verification with synthetic household data and fresh vaults only."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from openchronicle import content_privacy as privacy
from openchronicle import paths
from openchronicle import privacy_scope as scope
from openchronicle.config import CaptureConfig, Config

NAME = "合成王海宁"
FAMILY = "合成林知夏"


def cases():
    suffixes = [
        "的研究方向是数值模拟。", "正在整理公开资料。", "负责本次项目的技术讨论。",
        "认为这个方法需要更多验证。", "提出了一个新的实现思路。", "发布了一篇公开文章。",
        "完成了代码评审。", "参与了模型效果评估。", "希望保持上下文完整。",
        "需要把普通词保留下来。", "建议先运行回归测试。", "开始阅读文档。",
        "关注处理速度和准确率。", "表达了自己的看法。", "说明了当前的限制。",
        "已经准备好了演示材料。", "随后补充了一个例子。", "接下来会调整界面。",
        "的笔记仍然可以检索。", "，这段文字是公开示例。", " / public project notes",
        " — benchmark discussion", "及其整理的笔记。", "以及相关的公开资料。",
    ]
    result = [{"id": f"ordinary-{i:02}", "text": NAME+suffix, "sensitive": [NAME]}
              for i, suffix in enumerate(suffixes)]
    for i, (prefix, suffix) in enumerate([
        ("关于", "的介绍。"), ("参与者：", "，讨论主题为代码质量。"),
        ("作者", "写了一段公开说明。"), ("阅读了", "整理的材料。"),
        ("🧪 ", "正在测试 Unicode。"), ("示例中提到了", "负责的模块。"),
    ]):
        result.append({"id": f"surrounding-{i:02}", "text": prefix+NAME+suffix, "sensitive": [NAME]})
    neighbours = [
        ("的联系电话是 13800005678。", ["13800005678"], ["13800005678"]),
        ("的邮箱是 synthetic-boundary@example.invalid。", ["synthetic-boundary@example.invalid"], ["synthetic-boundary@example.invalid"]),
        ("设置 password=SyntheticGuard77! 后继续工作。", ["SyntheticGuard77!"], ["SyntheticGuard77!"]),
        ("与同事陈若溪一起讨论。", ["陈若溪"], []),
        ("与联系人周予安讨论实现细节。", ["周予安"], []),
        ("、陈若溪共同参与讨论。", ["陈若溪"], []),
        ("与家人"+FAMILY+"讨论。", [FAMILY], [FAMILY]),
        (FAMILY+"正在讨论。", [FAMILY], [FAMILY]),
    ]
    for i, (suffix, values, local) in enumerate(neighbours):
        result.append({"id": f"sensitive-{i:02}", "text": NAME+suffix,
                       "sensitive": [NAME, *values], "local": local})
    return result


def significant_positions(text, values):
    positions = set()
    for value in values:
        start = 0
        while (start := text.find(value, start)) >= 0:
            positions.update(start+i for i, c in enumerate(value) if c.isalnum())
            start += len(value)
    return positions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--retry-blocked", action="store_true")
    args = parser.parse_args()
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True, content_privacy_endpoint=args.endpoint))
    token_path, rpc = privacy.remote_token_path(), privacy._rpc
    fixture_sha = hashlib.sha256(json.dumps(cases(), ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    previous = {}
    if args.retry_blocked:
        report = json.loads(args.output.read_text())
        if report["fixture_sha256"] != fixture_sha:
            raise ValueError("Retry requires the same synthetic fixtures")
        previous = {(r["case"], r["variant"]): r for r in report["results"]}
    rows = []
    for case in cases():
        # Credentials have no reversible aliases in supported production data.
        variants = ("raw",) if any(kind == "secret" for _, _, kind in privacy.rule_spans(case["text"])) else ("raw", "old_alias")
        for variant in variants:
            old_result = previous.get((case["id"], variant))
            if old_result and not old_result.get("blocked"):
                rows.append(old_result)
                continue
            row = {"case": case["id"], "variant": variant}
            if old_result:
                row.update(previous_blocked=old_result["blocked"], previous_seconds=old_result["seconds"])
            calls, exposures = [], []
            def inspect(payload, timeout, cfg=None, *, case=case, exposures=exposures, calls=calls):
                text = payload["text"]
                exposures.append(any(v in text for v in [NAME, FAMILY, *case.get("local", [])]))
                started = time.monotonic()
                call = {"seconds": 0, "retries": 0, "attempts": 0}
                calls.append(call)
                try:
                    while True:
                        call["attempts"] += 1
                        try:
                            return rpc(payload, timeout, cfg)
                        except privacy.PrivacyBlocked as exc:
                            if exc.code != "detector_busy" or call["retries"] == 2:
                                raise
                            call["retries"] += 1
                            time.sleep(.5)
                finally:
                    call["seconds"] = time.monotonic()-started
            started = time.monotonic()
            with (tempfile.TemporaryDirectory(prefix="oc-general-boundaries-") as tmp,
                  patch.dict(os.environ, OPENCHRONICLE_ROOT=tmp),
                  patch.object(privacy, "remote_token_path", lambda: token_path),
                  patch.object(privacy, "_rpc", inspect)):
                paths.ensure_dirs()
                scope.save({"mode": "personal", "unknown_action": "mask", "members": [
                    {"id": "1"*32, "role": "self", "names": [NAME], "identifiers": {}},
                    {"id": "2"*32, "role": "family", "names": [FAMILY], "identifiers": {}}
                ], "unrelated": []}, "unset")
                old = privacy._alias("private_person", case["text"])
                try:
                    safe = privacy.sanitize_payload(case["text"] if variant == "raw" else old, cfg)
                    # Recover only our synthetic spans to measure the exact
                    # masking intervals; no production originals are read.
                    reconstructed, covered = "", set()
                    position = 0
                    for match in privacy.ALIAS_RE.finditer(safe):
                        reconstructed += safe[position:match.start()]
                        _, original = scope._original(match[0])
                        start = len(reconstructed)
                        reconstructed += original
                        covered.update(start+i for i, c in enumerate(original) if c.isalnum())
                        position = match.end()
                    reconstructed += safe[position:]
                    if "[SECRET]" in reconstructed:
                        # The fixture has exactly one credential, which is
                        # intentionally irreversible in the real pipeline.
                        secret = "SyntheticGuard77!"
                        start = reconstructed.index("[SECRET]")
                        reconstructed = reconstructed.replace("[SECRET]", secret, 1)
                        covered.update(start+i for i, c in enumerate(secret) if c.isalnum())
                    if reconstructed != case["text"]:
                        raise AssertionError("Synthetic round trip differs")
                    expected = significant_positions(case["text"], case["sensitive"])
                    row.update(missed_characters=len(expected-covered), extra_masked_characters=len(covered-expected),
                               registered_hidden=NAME not in safe and FAMILY not in safe,
                               pre_network_hidden=not any(exposures))
                    row["passed"] = row["missed_characters"] == 0 and row["extra_masked_characters"] == 0 and row["pre_network_hidden"]
                except privacy.PrivacyBlocked as exc:
                    row.update(passed=False, blocked=exc.code)
                except Exception as exc:
                    row.update(passed=False, error=type(exc).__name__)
            row.update(seconds=round(time.monotonic()-started, 4), model_calls=len(calls),
                       busy_retries=sum(c["retries"] for c in calls), rpc_attempts=sum(c["attempts"] for c in calls))
            rows.append(row)
            if len(rows)%10 == 0:
                print(json.dumps({"completed": len(rows), "passed": sum(r["passed"] for r in rows)}), flush=True)
            time.sleep(.15)
    report = {"synthetic_only": True, "fresh_vault_per_variant": True, "cases": len(cases()),
              "checks": len(rows), "passed": sum(r["passed"] for r in rows),
              "fixture_sha256": fixture_sha,
              "not_population_accuracy": True, "results": rows}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}), flush=True)


if __name__ == "__main__":
    main()
