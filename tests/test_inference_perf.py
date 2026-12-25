from __future__ import annotations

import json
import secrets
import time
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from openchronicle.writer import inference_perf as perf
from openchronicle.writer import llama_cpp as ll


def records(root):
    p = root / "logs" / "inference-performance.jsonl"
    assert p.stat().st_mode & 0o777 == 0o600
    return [json.loads(line) for line in p.read_text().splitlines()]


def test_accounting_and_trace(ac_root):
    secret = secrets.token_hex(12)
    with perf.Performance("timeline", False, time.monotonic() - 0.25) as m:
        m.begin("/props")
        m.response(SimpleNamespace(status_code=200, elapsed=timedelta(milliseconds=14)))
        m.begin("/v1/chat/completions")
        m.trace("connection.start_tls.started", {"server_hostname": secret})
        m.trace("connection.start_tls.complete", {"return_value": secret})
        m.trace(f"unsafe.{secret}.started", {secret: secret})
        m.response(SimpleNamespace(status_code=200, elapsed=timedelta(milliseconds=1200)))
        m.result(
            {
                "usage": {"prompt_tokens": 1000, "completion_tokens": 70, "secret": secret},
                "timings": {
                    "prompt_ms": 150.3,
                    "predicted_ms": 950,
                    "prompt_n": 25,
                    "cache_n": 975,
                    secret: secret,
                },
                "choices": [{"message": {"content": secret}}],
            }
        )
        m.outcome = "ok"
    (row,) = records(ac_root)
    assert row["cached_tokens"] == 975 and row["prefill_tokens"] == 25
    assert row["cache_hit_pct"] == 97.5
    assert row["prefill_ms"] == 150.3 and row["generation_ms"] == 950
    assert row["props_http_ms"] == 14 and row["completion_http_ms"] == 1200
    assert row["network_overhead_est_ms"] == 99.7 and row["queue_ms"] >= 249
    assert row["tls_ms"] >= 0
    assert secret not in json.dumps(row)


@pytest.mark.parametrize(
    "timings,details,cached,fresh,pct",
    [
        ({"prompt_n": 6, "cache_n": 4}, None, 4, 6, 40),
        ({"prompt_n": 0}, None, 10, 0, 100),
        ({}, {"cached_tokens": 0}, 0, 10, 0),
        ({}, {"cached_tokens": 9}, 9, 1, 90),
        ({}, None, None, None, None),
        ({"cache_n": 12}, None, None, None, None),
        ({"cache_n": 1, "prompt_n": 1}, None, None, None, None),
        ({"cache_n": True, "prompt_n": -5}, "private", None, None, None),
    ],
)
def test_missing_zero_and_inconsistent(timings, details, cached, fresh, pct):
    row = perf._counters({"prompt_tokens": 10, "prompt_tokens_details": details}, timings)
    assert (row["cached_tokens"], row["prefill_tokens"], row["cache_hit_pct"]) == (
        cached,
        fresh,
        pct,
    )
    assert row["generation_ms"] is None


def test_no_leak_on_error_or_malformed_timing(ac_root):
    secret = secrets.token_hex(16)
    with pytest.raises(RuntimeError), perf.Performance(secret, True, time.monotonic()) as m:
        m.begin("/" + secret)
        m.response(SimpleNamespace(status_code=502, elapsed=timedelta(seconds=1)))
        m.result(
            {
                "usage": {"prompt_tokens": 0, "prompt_tokens_details": secret},
                "timings": {
                    "prompt_ms": float("nan"),
                    "predicted_ms": float("inf"),
                    "cache_n": secret,
                },
            }
        )
        raise RuntimeError(secret)
    (row,) = records(ac_root)
    assert row["stage"] == "other" and row["phase"] == "other" and row["format_attempt"] == 2
    assert row["outcome"] == "http_error" and row["http_status"] == 502
    assert row["cache_hit_pct"] is None and row["network_overhead_est_ms"] is None
    assert row["prefill_ms"] is row["generation_ms"] is None
    assert secret not in json.dumps(row)


def test_negative_residual_not_network(ac_root):
    with perf.Performance("compact", False, time.monotonic()) as m:
        m.begin("/v1/chat/completions")
        m.response(SimpleNamespace(status_code=200, elapsed=timedelta(milliseconds=1)))
        m.result({"timings": {"prompt_ms": 50, "predicted_ms": 35}})
    assert records(ac_root)[0]["network_overhead_est_ms"] is None


def test_rotation(ac_root, monkeypatch):
    monkeypatch.setattr(perf, "_MAX_BYTES", 1)
    for _ in range(10):
        with perf.Performance("classifier", False, time.monotonic()):
            pass
    paths = list((ac_root / "logs").glob("inference-performance.jsonl*"))
    assert len(paths) == 4
    assert all(
        (p.stat().st_mode & 0o777) == 0o600 and json.loads(p.read_text())["stage"] == "classifier"
        for p in paths
    )


def test_log_unavailable_does_not_break_inference(ac_root, monkeypatch, caplog):
    secret = secrets.token_hex(10)

    def fail(_):
        raise OSError(secret)

    monkeypatch.setattr(perf, "_append", fail)
    monkeypatch.setattr(perf, "_warned", False)
    with perf.Performance("timeline", False, time.monotonic()):
        pass
    with (
        pytest.raises(RuntimeError, match="caller"),
        perf.Performance("timeline", False, time.monotonic()),
    ):
        raise RuntimeError("caller")
    assert secret not in caplog.text


@pytest.mark.parametrize("stage", ["timeline", "classifier", "reducer", "compact"])
@pytest.mark.parametrize("kind", ["ok", "no_timings", "timeout", "server_error", "split"])
def test_route_request_performance_and_privacy(ac_root, monkeypatch, stage, kind):
    secret = secrets.token_hex(18)
    hits = []

    def serve(request):
        path = request.url.path
        hits.append(path)
        if path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 4096}})
        if path == "/apply-template":
            return httpx.Response(200, json={"prompt": secret})
        if path == "/tokenize":
            return httpx.Response(200, json={"tokens": [1, 2, 3, 4]})
        assert path == "/v1/chat/completions"
        if kind == "timeout":
            raise httpx.ReadTimeout(secret)
        if kind == "server_error":
            return httpx.Response(502, json={"message": secret})
        v = {
            "model": secret,
            "choices": [
                {
                    "message": {
                        "content": secret,
                        "tool_calls": [{"function": {"name": secret, "arguments": secret}}],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                "prompt_tokens": 4,
                "completion_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 3, "other": secret},
            },
        }
        if kind == "ok":
            v["timings"] = {
                "cache_n": 3,
                "prompt_n": 1,
                "prompt_ms": 2.5,
                "predicted_ms": 22.1,
                "other": secret,
            }
        return httpx.Response(200, json=v)

    tr = httpx.MockTransport(serve)
    sync = httpx.Client(base_url="https://example.invalid", transport=tr)
    original = httpx.AsyncClient
    monkeypatch.setattr(ll, "_client", lambda _: sync)
    monkeypatch.setattr(ll, "_HAS_SLEEP_CLOCKS", True)
    monkeypatch.setattr(ll, "_sleep_offset", lambda: 0)
    monkeypatch.setattr(ll.httpx, "AsyncClient", lambda **kw: original(transport=tr, **kw))
    r = ll.Route("https://example.invalid", secret, 64, 2 if kind == "split" else None)

    def go():
        return r.complete(
            stage,
            [{"role": "user", "content": secret}],
            [{"value": secret}],
            "auto",
            False,
            0,
            lambda: None,
        )

    if kind in ("ok", "no_timings"):
        assert go().choices[0].message.content == secret
    else:
        with pytest.raises(ll.RouteError):
            go()
    (row,) = records(ac_root)
    assert row["stage"] == stage
    assert row["outcome"] == {
        "server_error": "http_error",
        "split": "input_limit",
        "no_timings": "ok",
    }.get(kind, kind)
    assert hits.count("/v1/chat/completions") == int(kind != "split")
    assert secret not in json.dumps(row) and "example.invalid" not in json.dumps(row)
    if kind in ("ok", "no_timings"):
        assert row["prefill_tokens"] == 1 and row["cache_hit_pct"] == 75
        assert row["generation_ms"] == (22.1 if kind == "ok" else None)
    if kind == "server_error":
        assert row["http_status"] == 502 and row["cache_hit_pct"] is None
    if kind == "timeout":
        assert row["http_status"] is None and row["network_overhead_est_ms"] is None
