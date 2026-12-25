"""One connection per round with an explicit cut on sleep."""

import httpx
import pytest

from openchronicle.writer import llama_cpp


@pytest.mark.parametrize("sleep_before_tokenize", [False, True])
def test_pool_lifetime(monkeypatch, ac_root, sleep_before_tokenize):
    seen = []
    clock = [0.0]
    monkeypatch.setattr(llama_cpp, "_HAS_SLEEP_CLOCKS", True)
    monkeypatch.setattr(llama_cpp, "_sleep_offset", lambda: clock[0])
    factory = httpx.AsyncClient
    clients = []

    def create(**kw):
        async def respond(r):
            seen.append((r.url.path, len(clients)))
            data = {
                "/health": {},
                "/props": {"default_generation_settings": {"n_ctx": 4096}},
                "/apply-template": {"prompt": "synthetic"},
                "/tokenize": {"tokens": [55, 32]},
                "/v1/chat/completions": {
                    "model": "m",
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            }
            return httpx.Response(200, json=data[r.url.path])

        instance = factory(transport=httpx.MockTransport(respond), **kw)
        clients.append(instance)
        return instance

    monkeypatch.setattr(llama_cpp.httpx, "AsyncClient", create)

    def guard():
        if sleep_before_tokenize and seen[-1][0] == "/apply-template":
            clock[0] = 2000.0

    route = llama_cpp.Route("https://test.invalid", "m", 256, None)
    route.complete(
        "classifier", [{"role": "user", "content": "test"}], None, "auto", False, 0, guard
    )
    assert len(clients) == 1 + int(sleep_before_tokenize)
    assert all(c.is_closed for c in clients)
    assert seen[-1] == ("/v1/chat/completions", len(clients))
    assert (("/health", 2) in seen) == sleep_before_tokenize
