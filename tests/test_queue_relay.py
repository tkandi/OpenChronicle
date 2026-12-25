import hashlib
import json
import threading
from contextlib import closing
from http.server import ThreadingHTTPServer

import httpx
import pytest

from openchronicle import queue_relay as relay


class Fake:
    def __init__(self):
        self.calls = []
        self.answer = (200, b'{"choices":[{"message":{"content":"ok"}}]}', 0)

    def request(self, *args):
        self.calls.append(args)
        if callable(self.answer):
            return self.answer()
        return self.answer


def service(path):
    return relay.Service(relay.Store(path, 60), Fake(), lambda: "off", b"x" * 32, 1, 1)


@pytest.fixture
def s(tmp_path):
    return service(tmp_path / "private")


def add(s, i=1):
    return s.submit(f"{i:064x}", "off", relay.encode({"model": "pa-agent", "messages": [i]}))


def test_key_scope_visibility_expiry_and_namespace(s, monkeypatch):
    key = add(s)
    assert add(s) == key
    with pytest.raises(relay.Refused):
        s.submit(f"{1:064x}", "off", b"bad")
    row = s.store.claim()
    s.process(row)
    s.process(row)
    assert len(s.upstream.calls) == 1
    assert s.upstream.calls[0][-1] == key
    assert s.visible(key)["state"] == "done" and add(s) == key
    with pytest.raises(ValueError):
        s.store.bind(b"other")
    s.revision = lambda: "unset"
    with pytest.raises(relay.Refused):
        s.visible(key)
    with pytest.raises(relay.Refused):
        add(s)
    s.revision = lambda: "off"
    now = relay.time.time()
    monkeypatch.setattr(relay.time, "time", lambda: now + 120)
    s.store.prune()
    assert s.store.get(key)["response"] is None
    with pytest.raises(relay.Refused):
        add(s)
    assert s.store.claim() is None


@pytest.mark.parametrize("status", [401, 403])
def test_trip_persists_and_reset_cannot_reactivate_job(s, status):
    key = add(s)
    next_key = add(s, 2)
    s.upstream.answer = (status, b"private", 0)
    s.process(s.store.claim())
    new = service(s.store.path.parent)
    assert new.store.claim() is None
    opened = new.store.status()["breaker"]["opened"]
    with pytest.raises(ValueError):
        new.store.reset_breaker(opened)
    hold = s.store.path.parent / "hold-upstream"
    hold.touch()
    new.store.reset_breaker(opened)
    assert new.store.claim() is None
    hold.unlink()
    assert new.store.claim()["id"] == next_key
    assert new.store.get(key)["phase"] == "quarantined"
    assert "private" not in json.dumps(new.store.status())


@pytest.mark.parametrize("failure", ["timeout", "server", "json", "lease", "scope", "oversize"])
def test_delivery_in_doubt_is_not_replayed_or_served(s, failure, monkeypatch):
    key = add(s)
    row = s.store.claim()

    def uncertain():
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout")
        if failure == "scope":
            s.revision = lambda: "unset"
        if failure == "oversize":
            monkeypatch.setattr(relay, "MAX_BODY", 1)
        return (502 if failure == "server" else 200, b"not-json", 0)

    s.upstream.answer = uncertain
    if failure != "lease":
        s.process(row)
    new = service(s.store.path.parent)
    assert new.store.get(key)["phase"] == "unknown"
    assert new.store.claim() is None
    assert not s.store.resolve(row, "ready", "stale")
    with pytest.raises(relay.Refused):
        add(new)
    with pytest.raises(relay.Refused):
        new.visible(key)
    with closing(new.store.connect()) as db:
        assert db.execute("SELECT payload FROM jobs").fetchone()[0] == row["payload"]


@pytest.mark.parametrize("kind", ["connect", "429"])
def test_fair_retry_limited(s, monkeypatch, kind):
    now = relay.time.time()
    monkeypatch.setattr(relay.time, "time", lambda: now)
    key = add(s)
    tail = add(s, 2)

    def reject():
        if kind == "connect":
            raise httpx.ConnectError("offline")
        return 429, b"", 60

    s.upstream.answer = reject
    s.process(s.store.claim())
    second = s.store.claim()
    assert second["id"] == tail
    s.store.resolve(second, "failed", "test")
    for i in range(1, relay.MAX_TRIES):
        if kind == "429":
            now += 59
        assert s.store.claim() is None
        now += 80
        s.process(s.store.claim())
    assert s.store.claim() is None
    assert s.store.get(key)["phase"] == "quarantined"
    assert len(s.upstream.calls) == relay.MAX_TRIES


@pytest.mark.parametrize("reason", ["privacy", "invalid", "hold", "changed", "age"])
def test_preflight_and_pre_send(s, reason):
    key = add(s)
    if reason == "changed":
        with closing(s.store.connect()) as db, db:
            db.execute("UPDATE jobs SET payload=x'44'")
    if reason == "age":
        with closing(s.store.connect()) as db, db:
            db.execute("UPDATE jobs SET submitted_at=0")
    row = s.store.claim()
    if reason == "privacy":
        s.revision = lambda: "unset"
    if reason == "invalid":
        s.revision = lambda: None
    if reason == "hold":
        (s.store.path.parent / "hold-upstream").touch()
    if row is not None:
        s.process(row)
    assert not s.upstream.calls
    assert s.store.get(key)["phase"] == "quarantined"


def test_loopback_credentials_hold_and_http_contract(s):
    with ThreadingHTTPServer(("127.0.0.1", 0), relay.Handler) as server:
        server.service = s
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            headers = {"Authorization": "Bearer " + s.secret.decode(), "X-OC-Privacy-Revision": "off",
                       "Idempotency-Key": hashlib.sha256(b"fixture").hexdigest()}
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                assert client.get("/health").status_code == 401
                assert client.get("/health", headers=headers).status_code == 200
                payload = {"messages": [], "model": "pa-agent"}
                key = client.post("/v1/queue/jobs", headers=headers, json=payload).json()["id"]
                s.process(s.store.claim())
                assert client.get("/v1/queue/jobs/" + key, headers=headers).json()["state"] == "done"
                reply = client.post("/v1/chat/completions", headers=headers, json=payload)
                assert reply.json()["choices"][0]["message"]["content"] == "ok"
                (s.store.path.parent / "hold-upstream").touch()
                assert client.get("/v1/models", headers=headers).status_code == 503
                assert len(s.upstream.calls) == 1
        finally:
            server.shutdown()
            thread.join()


def test_no_implicit_remote_or_private_authority():
    for url in ("https://example.invalid/v1", "http://127.0.0.1:1234/v1?token=fake"):
        with pytest.raises(ValueError):
            relay.Upstream({"base_url": url})


@pytest.mark.parametrize("confirm", [False, True])
def test_explicit_dependency_does_not_block_independent_jobs(s, monkeypatch, confirm):
    now = relay.time.time()
    monkeypatch.setattr(relay.time, "time", lambda: now)
    first = add(s)
    child = s.submit("f" * 64, "off", b"dependent", after=first)
    with pytest.raises(relay.Refused):
        s.submit("f" * 64, "off", b"dependent")
    with pytest.raises(relay.Refused):
        s.submit("d" * 64, "off", b"bad", after="e" * 64)
    third = add(s, 3)
    s.upstream.answer = (429, b"", 60)
    s.process(s.store.claim())
    row = s.store.claim()
    assert row["id"] == third
    s.process(row)
    assert s.store.claim() is None
    now += 61
    s.upstream.answer = Fake().answer if confirm else (502, b"", 0)
    s.process(s.store.claim())
    if confirm:
        assert s.store.claim()["id"] == child
    else:
        assert s.store.claim()["id"] == third
        assert s.store.get(child)["phase"] == "quarantined"


def test_https_requires_independent_exact_pin(monkeypatch):
    settings = dict(base_url="https://example.invalid/v1", key="fixture",
                    approved_https_host="example.invalid")
    with pytest.raises(ValueError):
        relay.Upstream(settings)
    with pytest.raises(ValueError):
        relay.Upstream(settings, "invalid")
    monkeypatch.setattr(httpx, "Client", lambda **kw: kw)
    http = relay.Upstream(settings, "example.invalid").http
    assert http["verify"] and not http["follow_redirects"] and not http["trust_env"]


def test_legacy_hold_survives_cold_restart_and_ledger(s):
    key = add(s)
    hold = s.store.path.parent / "hold-upstream"
    hold.touch()
    with closing(s.store.connect()) as db, db:
        db.execute("DELETE FROM delivery")
    for _ in range(2):
        new = service(s.store.path.parent)
        assert new.store.claim() is None
        assert new.store.get(key)["phase"] == "quarantined"
        assert new.store.get(key)["state"] == "queued"
        assert hold.is_file()
