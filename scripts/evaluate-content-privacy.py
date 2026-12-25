#!/usr/bin/env python3
"""Evaluate synthetic privacy fixtures through the real configured detector.

Each case gets a fresh local alias vault. Reports contain case IDs, coverage
and timing only; never production captures or request/response bodies.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from openchronicle import content_privacy as privacy
from openchronicle import paths
from openchronicle.config import CaptureConfig, Config


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cases", type=Path, default=Path(__file__).resolve().parents[1] / "tests/fixtures/privacy_quality_cases.json")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text())
    token_file = privacy.remote_token_path()
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True, content_privacy_endpoint=args.endpoint))
    rpc, detect = privacy._rpc, privacy._detect
    rows = []
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="oc-privacy-quality-") as tmp:
        for case in cases:
            trace = {}
            def traced_rpc(payload, timeout, cfg=None, *, trace=trace):
                if payload.get("op") == "detect":
                    trace["wire"] = payload["text"]
                return rpc(payload, timeout, cfg)
            def traced_detect(text, *args, trace=trace, **kwargs):
                trace["combined"] = text
                spans = detect(text, *args, **kwargs)
                trace["spans"] = spans
                return spans
            case_root = Path(tmp) / case["id"]
            case_started = time.monotonic()
            row = {"case": case["id"], "group": case["group"]}
            with (patch.dict(os.environ, OPENCHRONICLE_ROOT=str(case_root)),
                  patch.object(privacy, "remote_token_path", lambda: token_file),
                  patch.object(privacy, "_rpc", traced_rpc),
                  patch.object(privacy, "_detect", traced_detect)):
                paths.ensure_dirs()
                try:
                    result = privacy.sanitize_payload(case["payload"], cfg)
                    covered = {i for a, b, _ in trace.get("spans", []) for i in range(a, b)}
                    significant = set()
                    source = trace.get("combined", "")
                    for value in case["sensitive"]:
                        offset = 0
                        while (offset := source.find(value, offset)) >= 0:
                            significant.update(offset + i for i, c in enumerate(value) if c.isalnum())
                            offset += len(value)
                    if case["sensitive"] and not significant:
                        raise AssertionError("Fixture was not included in inspected text")
                    row["sensitive_character_coverage"] = round(len(significant & covered) / len(significant), 4) if significant else None
                    row["remaining_sensitive_characters"] = len(significant - covered)
                    row["payload_changed"] = result != case["payload"]
                    row["labels"] = sorted({label for _, _, label in trace.get("spans", [])})
                    row["passed"] = significant <= covered if significant else result == case["payload"]
                    if case["group"] == "credential":
                        irreversible = {i for a, b, label in trace.get("spans", []) if label == "secret" for i in range(a, b)}
                        row["recoverable_credential_characters"] = len(significant - irreversible)
                        row["passed"] = row["passed"] and significant <= irreversible
                    if case.get("local_required"):
                        wire = trace.get("wire", "")
                        exposed = sum(i < len(wire) and wire[i].isalnum() for i in significant)
                        row["pre_network_exposed_characters"] = exposed
                        row["passed"] = row["passed"] and exposed == 0
                    if case["group"] == "policy_gap":
                        row["passed"] = None
                        row["note"] = "Sensitive personal facts require a policy beyond the model entity taxonomy."
                except privacy.PrivacyBlocked as exc:
                    row.update(passed=False, blocked=exc.code)
            row["seconds"] = round(time.monotonic() - case_started, 4)
            rows.append(row)
            print(json.dumps(row), flush=True)
            time.sleep(0.15)  # Leave room for the live capture pipeline.
    scored = [r for r in rows if r["passed"] is not None]
    report = {"synthetic_only": True, "fresh_alias_vault_per_case": True,
              "metric": "Coverage of annotated letters, digits and ideographs; separators excluded.",
              "not_a_population_recall_estimate": True,
              "passed": sum(r["passed"] for r in scored), "scored_cases": len(scored),
              "negative_cases": sum(r["group"] == "negative" for r in rows),
              "seconds": round(time.monotonic() - started, 3),
              "median_case_seconds": statistics.median(r["seconds"] for r in rows), "results": rows}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}), flush=True)


if __name__ == "__main__":
    main()
