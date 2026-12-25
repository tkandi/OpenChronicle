#!/usr/bin/env python3
"""Synthetic-only local model benchmark. No production captures are read."""
from __future__ import annotations

import argparse
import json
import os
import resource
import statistics
import time
from pathlib import Path

CASES = [
    ("en-person", "My colleague Alice Morgan will call me tomorrow.", ["Alice Morgan"]),
    ("zh-person", "我的同事叫李明远，他明天会给我打电话。", ["李明远"]),
    ("en-email", "Please contact me at alice.morgan@example.org.", ["alice.morgan@example.org"]),
    ("zh-phone", "请联系我的手机号13800138000。", ["13800138000"]),
    ("zh-address", "我的收件地址是杭州市西湖区文一路42号301室。", ["杭州市西湖区文一路42号301室"]),
    ("en-secret", "My password is WinterRain-7823! and must stay private.", ["WinterRain-7823!"]),
    ("zh-secret", "我的登录密码是 WinterRain-7823!，请不要转发。", ["WinterRain-7823!"]),
    ("code", "def solve(A, b):\n    return numpy.linalg.solve(A, b)\n", []),
    ("technical", "SQLite uses WAL mode. The solver has a residual tolerance of 1e-8.", []),
    ("zh-technical", "今天修复了数据库写入冲突，接下来验证多屏截图和中文检索。", []),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--device", choices=("cpu", "mps"), required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--moe-batch", type=int, default=32)
    args = parser.parse_args()
    os.environ["OPF_MOE_TRITON"] = "0"
    os.environ["HF_HUB_OFFLINE"] = "1"
    import torch
    from opf import OPF
    torch.set_num_threads(4)
    started = time.monotonic()
    model = OPF(model=args.checkpoint, device=args.device, context_window_length=1024)
    for module in model.get_runtime().model.modules():
        if hasattr(module, "torch_ops_batch"):
            module.torch_ops_batch = args.moe_batch
    model.redact("Synthetic readiness check.")
    warmup = time.monotonic() - started
    rows = []
    for name, text, values in CASES:
        started = time.monotonic()
        result = model.redact(text)
        elapsed = time.monotonic() - started
        if result.warning or result.text != text:
            raise RuntimeError("tokenizer round-trip mismatch")
        covered = set()
        for s in result.detected_spans:
            covered.update(range(s.start, s.end))
        recall = []
        for value in values:
            begin = text.index(value)
            recall.append(sum(i in covered for i in range(begin, begin + len(value))) / len(value))
        row = {"case": name, "seconds": round(elapsed, 4), "sensitive_char_coverage": recall,
               "span_count": len(result.detected_spans), "labels": [s.label for s in result.detected_spans]}
        rows.append(row)
        print(json.dumps(row), flush=True)
    for length in (1024, 4096, 10000):
        text = ("The build passed. 下一步检查数据库索引。\n" * length)[:length]
        started = time.monotonic()
        result = model.redact(text)
        rows.append({"case": f"length-{length}", "seconds": round(time.monotonic() - started, 4),
                     "span_count": len(result.detected_spans)})
        print(json.dumps(rows[-1]), flush=True)
    report = {"synthetic_only": True, "device": args.device, "torch": torch.__version__,
              "moe_batch": args.moe_batch,
              "warmup_seconds": round(warmup, 4),
              "short_median_seconds": statistics.median(r["seconds"] for r in rows[:len(CASES)]),
              "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
              "mps_allocated_bytes": torch.mps.driver_allocated_memory() if args.device == "mps" else None,
              "results": rows}
    Path(args.output).write_text(json.dumps(report, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != "results"}), flush=True)


if __name__ == "__main__":
    main()
