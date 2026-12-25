from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path

import httpx


def service_module():
    spec = importlib.util.spec_from_file_location("privacy_supervisor_test", Path(__file__).parents[1] / "scripts/content-privacy-supervisor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_management_credentials_cannot_be_replaced_by_inspection_credentials():
    module = service_module()
    class Manager:
        calls = []
        def snapshot(self):
            return {"ok": True, "worker": {"state": "stopped"}}
        def control(self, action):
            if action not in {"start", "stop", "restart"}:
                raise ValueError("invalid_operation")
            self.calls.append(action)
            return {"ok": True}
        def inspect(self, body):
            raise RuntimeError("worker_unavailable")
    manager = Manager()
    server = module.make_server(manager, "R"*43, "A"*43, 0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            assert client.post("/admin/v1/control", json={"action":"stop"}).status_code == 401
            assert client.post("/admin/v1/control", json={"action":"stop"}, headers={"Authorization":"Bearer "+"R"*43}).status_code == 401
            admin = {"Authorization":"Bearer "+"A"*43}
            assert client.post("/admin/v1/status", json={}, headers=admin).json()["worker"]["state"] == "stopped"
            assert client.post("/admin/v1/control", json={"action":"start"}, headers=admin).status_code == 200
            assert client.post("/admin/v1/control", json={"action":"shell"}, headers=admin).status_code == 400
            assert client.post("/v1/inspect", json={"op":"detect","text":"SYNTHETIC_PRIVATE_BODY"}, headers={"Authorization":"Bearer "+"R"*43}).status_code == 503
            assert manager.calls == ["start"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)


def test_desired_stopped_state_survives_supervisor_restart(tmp_path, monkeypatch):
    module = service_module()
    class Job:
        def terminate(self):
            pass
        def close(self):
            pass
    manager = module.Manager(tmp_path, job_factory=Job)
    assert manager.desired is True
    manager.control("stop")
    assert json.loads((tmp_path/"supervisor-state.json").read_text())["desired_running"] is False
    restored = module.Manager(tmp_path, job_factory=Job)
    assert restored.desired is False and restored.snapshot()["worker"]["state"] == "stopped"
    manager.close()
    restored.close()


def test_corrupt_state_does_not_start_a_model(tmp_path):
    module = service_module()
    class Job:
        def close(self):
            pass
    (tmp_path/"supervisor-state.json").write_text('{"desired_running":"yes"}')
    manager = module.Manager(tmp_path, job_factory=Job)
    assert manager.desired is False and manager.last_error == "state_file_invalid"
    assert manager.snapshot()["worker"]["state"] == "stopped"
