from __future__ import annotations

import httpx
import pytest

from openchronicle.config import from_mapping
from openchronicle.writer import llama_cpp


@pytest.fixture(autouse=True)
def fast_retry_and_clean_cache(monkeypatch):
    monkeypatch.setattr(llama_cpp, "_PREFLIGHT_BACKOFFS", (0.0, 0.0))
    llama_cpp._PROPS_CACHE.clear()
    yield
    llama_cpp._PROPS_CACHE.clear()


def _model_cfg(origin: str = "https://resilience.invalid"):
    return from_mapping(
        {
            "models": {
                "default": {
                    "model": "openai/test-model",
                    "base_url": f"{origin}/v1",
                    "llama_cpp": True,
                    "max_tokens": 128,
                    "api_key_env": "",
                }
            }
        }
    ).model_for("classifier")


def test_sync_preflight_retries_transient_connect_timeout_and_caches_props(ac_root, monkeypatch):
    hits = []
    checks = []
    props_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal props_attempts
        path = request.url.path
        hits.append(path)
        if path == "/props":
            props_attempts += 1
            if props_attempts == 1:
                raise httpx.ConnectTimeout("transient connect timeout")
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 8192}})
        if path == "/apply-template":
            return httpx.Response(200, json={"prompt": "rendered"})
        if path == "/tokenize":
            return httpx.Response(200, json={"tokens": [1, 2, 3]})
        assert path == "/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        )

    sync = httpx.Client(base_url="https://resilience.invalid", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llama_cpp, "_client", lambda _: sync)
    route = llama_cpp.Route("https://resilience.invalid", "test-model", 128, None)

    first = route.complete(
        "timeline", [{"role": "user", "content": "hi"}], None, "auto", False, 0,
        lambda: checks.append(len(hits)),
    )
    assert first.choices[0].message.content == "ok"
    assert hits == ["/props", "/props", "/apply-template", "/tokenize", "/v1/chat/completions"]
    assert checks[0] == 1  # check_scope invoked between preflight retries

    # Second call within TTL hits /props cache without extra network call
    hits.clear()
    second = route.complete(
        "timeline", [{"role": "user", "content": "hi"}], None, "auto", False, 0, lambda: None,
    )
    assert second.choices[0].message.content == "ok"
    assert hits == ["/apply-template", "/tokenize", "/v1/chat/completions"]

    # probe() bypasses /props cache
    hits.clear()
    monkeypatch.setattr(
        sync,
        "_transport",
        httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json=(
                    {"default_generation_settings": {"n_ctx": 8192}}
                    if req.url.path == "/props"
                    else {"data": [{"id": "test-model"}]}
                ),
            )
        ),
    )
    route.probe(timeout=5.0)
    assert hits == []  # replacement transport used directly
    sync.close()


def test_props_cache_invalidates_on_error_and_sleep(monkeypatch):
    clock = {"mono": 100.0, "sleep": 0.0}
    monkeypatch.setattr(llama_cpp.time, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(llama_cpp, "_HAS_SLEEP_CLOCKS", True)
    monkeypatch.setattr(llama_cpp, "_sleep_offset", lambda: clock["sleep"])

    calls = []
    fail_next = {"flag": False}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 8192}})
        if fail_next["flag"]:
            return httpx.Response(502, json={"error": "bad gateway"})
        return httpx.Response(200, json={"ok": True})

    sync = httpx.Client(base_url="https://cache.invalid", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llama_cpp, "_client", lambda _: sync)
    route = llama_cpp.Route("https://cache.invalid", "test-model", 128, None)

    assert route.context() == 8192
    assert route.context() == 8192
    assert calls == ["/props"]

    # After macOS sleep, cached /props is invalidated
    clock["sleep"] = 10.0
    assert route.context() == 8192
    assert calls == ["/props", "/props"]

    # After TTL expiry, cached /props is refreshed
    clock["mono"] += llama_cpp._PROPS_CACHE_TTL + 1.0
    assert route.context() == 8192
    assert calls == ["/props", "/props", "/props"]

    # On 502 error on another endpoint, cached /props is invalidated
    fail_next["flag"] = True
    with pytest.raises(llama_cpp.RouteError, match="HTTP 502"):
        route.request("/apply-template", {})
    fail_next["flag"] = False
    assert route.context() == 8192
    assert calls.count("/props") == 4
    sync.close()


def test_preflight_retry_respects_scope_change(monkeypatch):
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectTimeout("timeout")

    sync = httpx.Client(base_url="https://scope.invalid", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llama_cpp, "_client", lambda _: sync)
    route = llama_cpp.Route("https://scope.invalid", "test-model", 128, None)

    def scope_changed():
        raise PermissionError("scope changed")

    with pytest.raises(PermissionError, match="scope changed"):
        route.request("/props", retry_check=scope_changed)
    assert attempts == 1
    sync.close()


def test_classifier_http_scope_reuses_single_client_and_retries_preflight(ac_root, monkeypatch):
    monkeypatch.setattr(llama_cpp, "_HAS_SLEEP_CLOCKS", True)
    monkeypatch.setattr(llama_cpp, "_sleep_offset", lambda: 0.0)
    real_async = httpx.AsyncClient
    clients = []
    seen = []
    failed_once = {"done": False}

    def make_client(**kwargs):
        assert kwargs["limits"].keepalive_expiry == llama_cpp._KEEPALIVE_EXPIRY

        async def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            seen.append((path, len(clients)))
            if path == "/apply-template" and not failed_once["done"]:
                failed_once["done"] = True
                raise httpx.ReadTimeout("transient read timeout")
            if path == "/props":
                return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 4096}})
            if path == "/apply-template":
                return httpx.Response(200, json={"prompt": "rendered"})
            if path == "/tokenize":
                return httpx.Response(200, json={"tokens": [1, 2]})
            return httpx.Response(
                200,
                json={
                    "model": "test-model",
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            )

        client = real_async(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(llama_cpp.httpx, "AsyncClient", make_client)
    cfg = _model_cfg("https://scope-pool.invalid")
    route = llama_cpp.Route.from_config(cfg)

    with llama_cpp.classifier_http_scope(cfg):
        # Turn 1: /apply-template fails once -> resets AsyncClient -> retries -> succeeds
        route.complete("classifier", [{"role": "user", "content": "turn 1"}], None, "auto", False, 0, lambda: None)
        assert len(clients) == 2
        assert clients[0].is_closed and not clients[1].is_closed

        # Turn 2: reuses the exact same AsyncClient (#2) AND cached /props!
        route.complete("classifier", [{"role": "user", "content": "turn 2"}], None, "auto", False, 0, lambda: None)
        assert len(clients) == 2
        assert not clients[1].is_closed

    assert all(c.is_closed for c in clients)
    assert seen == [
        ("/props", 1),
        ("/apply-template", 1),
        ("/apply-template", 2),
        ("/tokenize", 2),
        ("/v1/chat/completions", 2),
        ("/apply-template", 2),
        ("/tokenize", 2),
        ("/v1/chat/completions", 2),
    ]


def test_sync_client_uses_extended_keepalive_and_resets_on_transport_error(monkeypatch):
    origin = "https://keepalive-test.invalid"
    client1 = llama_cpp._client(origin)
    try:
        assert client1._transport._pool._keepalive_expiry == llama_cpp._KEEPALIVE_EXPIRY
        assert llama_cpp._client(origin) is client1
        llama_cpp._reset_client(origin, client1)
        assert client1.is_closed
        client2 = llama_cpp._client(origin)
        assert client2 is not client1
        llama_cpp._reset_client(origin, client2)
    finally:
        llama_cpp._reset_client(origin, client1)
