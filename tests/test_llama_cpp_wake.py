from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from openchronicle.writer import llama_cpp

COMPLETIONS = "/v1/chat/completions"


@pytest.fixture
def sleep_clock(monkeypatch):
    clock = {"slept": 0.0}
    monkeypatch.setattr(llama_cpp, "_HAS_SLEEP_CLOCKS", True)
    monkeypatch.setattr(llama_cpp, "_sleep_offset", lambda: clock["slept"])
    monkeypatch.setattr(llama_cpp, "_WAKE_POLL_INTERVAL", 0.01)
    return clock


def install_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient
    clients = []

    def new_client(**kwargs):
        async def handle(request):
            return await handler(client, request)

        client = real_client(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(llama_cpp.httpx, "AsyncClient", new_client)
    return clients


def test_classifier_resumes_same_request_on_wake(tmp_path, monkeypatch, sleep_clock):
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path))
    requests = []
    completions = []
    cancelled = []
    checked = []
    preflight = {
        "/props": {"default_generation_settings": {"n_ctx": 8192}},
        "/apply-template": {"prompt": "synthetic"},
        "/tokenize": {"tokens": [1, 2, 3]},
    }

    async def handler(client, request):
        path = request.url.path
        requests.append(path)
        if path in preflight:
            return httpx.Response(200, json=preflight[path])
        if path == "/health":
            assert cancelled and completions[0][0].is_closed
            status = 503 if requests.count(path) == 1 else 200
            return httpx.Response(status, json={})
        assert path == COMPLETIONS
        completions.append((client, json.loads(request.content)))
        if len(completions) == 1:
            sleep_clock["slept"] = 1200.0
            try:
                await asyncio.Future()
            finally:
                cancelled.append(True)
        return httpx.Response(200, json={
            "model": "test-model",
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        })

    install_transport(monkeypatch, handler)
    route = llama_cpp.Route("https://test.invalid", "test-model", 128, None)
    result = route.complete(
        "classifier", [{"role": "user", "content": "synthetic"}], None, "auto",
        False, 0, lambda: checked.append(list(requests)),
    )

    assert requests == [*preflight, COMPLETIONS, "/health", "/health", COMPLETIONS]
    assert checked[-2] == [*preflight, COMPLETIONS, "/health", "/health"]
    assert completions[0][0] is not completions[1][0]
    assert completions[0][1] == completions[1][1]
    assert result.choices[0].message.content == "ok"


def test_ordinary_timeout_does_not_retry_without_sleep(monkeypatch, sleep_clock):
    async def handler(_client, request):
        assert request.url.path == COMPLETIONS
        raise httpx.ReadTimeout("synthetic timeout")

    clients = install_transport(monkeypatch, handler)
    route = llama_cpp.Route("https://test.invalid", "test-model", 128, None)
    with pytest.raises(llama_cpp.RouteError, match=r"failed \(ReadTimeout\)"):
        route.request(COMPLETIONS, {}, wake_retry_check=lambda: None)
    assert len(clients) == 1
    assert clients[0].is_closed


def test_transport_error_at_wake_checks_scope_before_replay(monkeypatch, sleep_clock):
    paths = []

    async def handler(_client, request):
        paths.append(request.url.path)
        if request.url.path == COMPLETIONS:
            sleep_clock["slept"] = 1200.0
            raise httpx.ReadError("synthetic disconnect")
        assert request.url.path == "/health"
        return httpx.Response(200)

    def scope_changed():
        raise PermissionError("test scope changed")

    install_transport(monkeypatch, handler)
    route = llama_cpp.Route("https://test.invalid", "test-model", 128, None)
    with pytest.raises(PermissionError, match="test scope changed"):
        route.request(COMPLETIONS, {}, wake_retry_check=scope_changed)
    assert paths == [COMPLETIONS, "/health"]
