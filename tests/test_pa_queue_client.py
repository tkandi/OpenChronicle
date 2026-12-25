"""Synthetic transport and routing contracts. Never contact a running relay."""

import io

import pytest

from openchronicle.config import Config, ModelConfig
from openchronicle.writer import llm, pa_queue_client as queue

BASE = "http://127.0.0.1:13579/v1"


@pytest.fixture(autouse=True)
def local_queue(monkeypatch):
    monkeypatch.setenv("PA_OC_QUEUE_URL", BASE)
    monkeypatch.delenv("OPENCHRONICLE_LLM_MOCK", raising=False)


def config(base):
    return Config(models={"default": ModelConfig(model="openai/pa-agent", base_url=base)})


def test_retries_share_key_without_credentials_but_not_across_scopes_or_stages():
    def packet(stage="classifier", rev="r1", credential="demo", text="sample"):
        opts = dict(api_base=BASE + "/", api_key=credential, extra_headers={"Keep": credential},
                    messages=[{"content": text, "role": "user"}], model="example")
        queue.add_headers(opts, stage, rev)
        headers = opts["extra_headers"]
        assert headers["X-OC-Privacy-Revision"] == rev
        assert headers["Keep"] == credential
        return headers["Idempotency-Key"]

    key = packet()
    assert len(key) == 64 and key == packet(credential="other")
    assert len({key, packet(rev="r2"), packet(stage="timeline"), packet(text="new")}) == 4


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:13579/v1", "http://localhost:13579/v1", "http://invalid.example/v1",
    "http://127.0.0.1/v1", BASE + "?x=test", BASE + "#unsafe", BASE + "/other",
    "http://user@127.0.0.1:13579/v1",
])
def test_explicit_invalid_targets_fail_closed(monkeypatch, url):
    monkeypatch.setenv("PA_OC_QUEUE_URL", url)
    with pytest.raises(ValueError):
        queue.selected(url)


def test_only_selected_route_receives_headers(ac_root, monkeypatch):
    import litellm
    calls = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: calls.append(kw) or {"choices": []})
    for base in [BASE, "https://model.example/v1"]:
        llm.call_llm(config(base), "timeline", messages=[{"role": "user", "content": "demo"}])
    assert calls[0]["extra_headers"]["X-OC-Privacy-Revision"] == "off"
    assert "Idempotency-Key" in calls[0]["extra_headers"]
    assert "extra_headers" not in calls[1]


@pytest.mark.parametrize("advertised", [True, False])
def test_ping_uses_catalogue_without_enqueuing_inference(monkeypatch, advertised):
    import litellm
    seen = []

    class Client:
        def open(self, request, timeout):
            seen.append((request.full_url, request.get_method(), timeout))
            return io.BytesIO(b'{"data":[{"id":"pa-agent"}]}' if advertised else b'{"data":[]}')

    def opener(proxy, redirect):
        assert proxy.proxies == {}
        assert redirect.redirect_request(None) is None
        return Client()

    monkeypatch.setattr(queue, "build_opener", opener)
    monkeypatch.setattr(litellm, "completion", lambda **kw: pytest.fail("probe enqueued work"))
    assert llm.ping_stage(config(BASE), "timeline", timeout=2).ok is advertised
    assert seen == [(BASE + "/models", "GET", 2)]
