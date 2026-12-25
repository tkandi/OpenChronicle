from __future__ import annotations

import time
import uuid

import pytest
from mcp.server import MCPServer
from starlette.testclient import TestClient

from openchronicle import privacy_admin, privacy_console
from openchronicle.config import Config


@pytest.fixture
def console_client(ac_root):
    cfg = Config()
    server = MCPServer("console-test")
    privacy_console.register(server, cfg)
    app = server.streamable_http_app(stateless_http=True)
    with TestClient(app, base_url=privacy_console.origin(cfg), client=("127.0.0.1", 10000)) as client:
        yield cfg, client


def login(cfg, client):
    grant = privacy_console.open_url(cfg).split("#grant=", 1)[1]
    response = client.post("/privacy/api/login", json={"grant": grant}, headers={"Origin": privacy_console.origin(cfg)})
    assert response.status_code == 200
    return response.json()["csrf"], grant


def test_local_login_is_one_time_and_metadata_requires_session(console_client):
    cfg, client = console_client
    assert client.get("/privacy").status_code == 200
    assert client.get("/privacy/api/summary").status_code == 401
    _, grant = login(cfg, client)
    response = client.get("/privacy/api/summary")
    assert response.status_code == 200 and response.json()["stores_content"] is False
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert client.post("/privacy/api/login", json={"grant": grant}, headers={"Origin": privacy_console.origin(cfg)}).status_code == 401


def test_cross_origin_and_proxy_access_are_rejected(console_client):
    cfg, client = console_client
    login(cfg, client)
    for headers in [{"Origin":"https://example.invalid"}, {"Host":"evil.example"},
                    {"X-Forwarded-For":"127.0.0.1"}, {"Sec-Fetch-Site":"cross-site"}]:
        assert client.get("/privacy/api/summary", headers=headers).status_code == 403


def test_remote_peer_cannot_use_console(ac_root):
    cfg = Config()
    server = MCPServer("remote-test")
    privacy_console.register(server, cfg)
    with TestClient(server.streamable_http_app(stateless_http=True), base_url=privacy_console.origin(cfg), client=("192.0.2.10", 4000)) as client:
        assert client.get("/privacy").status_code == 403


def test_controls_require_csrf_and_are_idempotent(console_client, monkeypatch):
    cfg, client = console_client
    csrf, _ = login(cfg, client)
    calls = []
    monkeypatch.setattr(privacy_admin, "request", lambda *a, **kw: calls.append(kw.get("action")) or {"ok":True})
    body = {"id":uuid.uuid4().hex,"action":"worker_start"}
    assert client.post("/privacy/api/actions", json=body).status_code == 403
    headers = {"Origin":privacy_console.origin(cfg),"X-OC-CSRF":csrf}
    assert client.post("/privacy/api/actions", json=body, headers=headers).status_code == 202
    assert client.post("/privacy/api/actions", json=body, headers=headers).status_code == 202
    for _ in range(30):
        rows = client.get("/privacy/api/operations").json()["items"]
        if rows and rows[0]["state"] == "complete":
            break
        time.sleep(.01)
    assert calls == ["start"] and rows[0]["state"] == "complete"
    assert client.post("/privacy/api/actions", json={**body,"action":"worker_stop"}, headers=headers).status_code == 409
    assert client.post("/privacy/api/actions", json={"id":uuid.uuid4().hex,"action":"execute_shell"}, headers=headers).status_code == 400


def test_login_rejects_oversize_input(console_client):
    cfg, client = console_client
    response = client.post("/privacy/api/login", content=b"x"*2000, headers={"Origin":privacy_console.origin(cfg)})
    assert response.status_code == 400


@pytest.mark.parametrize("hours", [24, 168])
def test_disabled_console_reports_policy_without_creating_history(console_client, ac_root, hours):
    cfg, client = console_client
    cfg.capture.content_privacy_retention_hours = hours
    login(cfg, client)
    path = ac_root / "private/content-privacy/pending.sqlite3"
    assert not path.exists()
    pipeline = client.get("/privacy/api/summary").json()["pipeline"]
    assert pipeline["health"]["state"] == "disabled"
    assert pipeline["capture_queue"]["retention_hours"] == hours
    assert not path.exists()

    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b"unreadable synthetic database")
    queue = client.get("/privacy/api/summary").json()["pipeline"]["capture_queue"]
    assert queue["unavailable"] and "expired" not in queue and "count" not in queue
    assert queue["retention_hours"] == hours
    assert path.read_bytes() == b"unreadable synthetic database"


def test_console_rechecks_disabled_flag_after_configuration_edit(console_client, ac_root):
    cfg, client = console_client
    cfg.capture.content_privacy_enabled = True
    login(cfg, client)
    (ac_root / "config.toml").write_text("[capture]\ncontent_privacy_enabled = false\n")
    pipeline = client.get("/privacy/api/summary").json()["pipeline"]
    assert pipeline["health"]["state"] == "disabled" and not pipeline["content_privacy_enabled"]
    assert not (ac_root / "private/content-privacy/pending.sqlite3").exists()
