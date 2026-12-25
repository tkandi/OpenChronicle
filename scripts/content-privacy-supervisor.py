#!/usr/bin/env python3
"""Private Windows control plane and offline model supervisor.

Only fixed start/stop/restart controls are exposed. Inspection credentials and
administration credentials are separate. Request bodies are never logged.
Windows Job Objects terminate owned model children if this supervisor dies.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import hmac
import importlib.util
import json
import math
import multiprocessing
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REVISION = "7ffa9a043d54d1be65afb281eddf0ffbe629385b"
MAX_BYTES = 2_000_000
MODEL_SHA256 = "9c262cbe68a0c8a50590a648ef8341a2b7d3be1fa11dfb79893fe0b03ce57b5c"


def failure_body(code):
    return json.dumps({"ok": False, "error": code, "model": "openai/privacy-filter",
                       "revision": REVISION, "device": "cuda", "protocol": "opf-spans-v1",
                       "offset_unit": "unicode_codepoint"}).encode()


class WindowsJob:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("windows_job_required")
        from ctypes import wintypes as w
        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", w.DWORD), ("minimum_working_set", ctypes.c_size_t),
                        ("maximum_working_set", ctypes.c_size_t), ("active_processes", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class Limits(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = w.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        self.kernel.SetInformationJobObject.restype = w.BOOL
        self.kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.kernel.OpenProcess.restype = w.HANDLE
        self.kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.kernel.AssignProcessToJobObject.restype = w.BOOL
        self.kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        self.kernel.TerminateJobObject.restype = w.BOOL
        self.kernel.CloseHandle.argtypes = [w.HANDLE]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        limits = Limits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.handle or not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            if self.handle:
                self.kernel.CloseHandle(self.handle)
            raise RuntimeError("job_guard_unavailable")

    def assign(self, pid):
        process = self.kernel.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise RuntimeError("job_assignment_failed")
        try:
            if not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise RuntimeError("job_assignment_failed")
        finally:
            self.kernel.CloseHandle(process)

    def terminate(self):
        if not self.kernel.TerminateJobObject(self.handle, 0):
            raise RuntimeError("worker_stop_failed")

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def worker_entry(root: str, gate, incoming, outgoing):
    # Before assignment to the lifetime job, a child may only wait. If its
    # parent dies in that tiny startup window, it exits without loading a GPU.
    if not gate.wait(10):
        raise SystemExit(3)
    send_lock = threading.Lock()
    def send(kind, data):
        with send_lock:
            outgoing.send((kind, data))
    phase = "startup"
    with open(os.devnull, "w") as quiet:
        sys.stdout = sys.stderr = quiet
        try:
            os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OPF_MOE_TRITON="0",
                              TIKTOKEN_CACHE_DIR=str(Path(root) / "tokenizer-cache"))
            script = Path(root) / "content-privacy-service.py"
            spec = importlib.util.spec_from_file_location("privacy_worker", script)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            digest = hashlib.sha256()
            with (Path(root) / "original/model.safetensors").open("rb") as stream:
                for block in iter(lambda: stream.read(1024*1024), b""):
                    digest.update(block)
            if digest.hexdigest() != MODEL_SHA256:
                raise RuntimeError("model_integrity_failed")
            detector = module.load_detector(Path(root) / "original", REVISION, "cuda")
            detector.identity["weights_verified"] = True
            capacity = threading.BoundedSemaphore(8)
            def heartbeat():
                while True:
                    send("health", detector.inspect(b'{"op":"health"}'))
                    time.sleep(1)
            threading.Thread(target=heartbeat, daemon=True, name="worker-heartbeat").start()
            phase = "running"
            def inspect(identifier, body):
                try:
                    data = json.dumps(detector.inspect(body)).encode()
                    send(identifier, data if len(data) <= MAX_BYTES else failure_body("inspection_failed"))
                finally:
                    capacity.release()
            with ThreadPoolExecutor(max_workers=8) as pool:
                while True:
                    identifier, body = incoming.recv()
                    if capacity.acquire(blocking=False):
                        pool.submit(inspect, identifier, body)
                    else:
                        send(identifier, failure_body("detector_busy"))
        except BaseException as exc:
            reason = str(exc) if str(exc) in {"model_integrity_failed", "cuda_unavailable", "checkpoint_unavailable"} else "worker_start_failed" if phase == "startup" else "worker_exited"
            with suppress(OSError, EOFError):
                send("fatal", reason)
            raise SystemExit(1) from None


def read_token(path):
    token = Path(path).read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise RuntimeError("invalid_service_credential")
    return token


class HostMetrics:
    def __init__(self):
        self.previous = None
        self.value = {}
        self.lock = threading.Lock()

    def sample(self):
        value = {"cpu_percent": None, "memory_total_mib": None, "memory_used_mib": None, "gpu": {}}
        if os.name == "nt":
            from ctypes import wintypes as w
            class Memory(ctypes.Structure):
                _fields_ = [("length", w.DWORD), ("load", w.DWORD), *[(name, ctypes.c_uint64) for name in
                    ("total_phys", "avail_phys", "total_page", "avail_page", "total_virtual", "avail_virtual", "avail_extended")]]
            class FileTime(ctypes.Structure):
                _fields_ = [("low", w.DWORD), ("high", w.DWORD)]
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            memory = Memory()
            memory.length = ctypes.sizeof(memory)
            if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
                value.update(memory_total_mib=round(memory.total_phys/1048576),
                             memory_used_mib=round((memory.total_phys-memory.avail_phys)/1048576))
            idle, system, user = FileTime(), FileTime(), FileTime()
            if kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
                current = tuple(t.high * 2**32 + t.low for t in (idle, system, user))
                if self.previous:
                    d = [a-b for a, b in zip(current, self.previous, strict=True)]
                    if d[1]+d[2]>0:
                        value["cpu_percent"] = round(max(0, min(100, (1-d[0]/(d[1]+d[2]))*100)), 1)
                self.previous = current
        executable = shutil.which("nvidia-smi")
        if executable:
            try:
                completed = subprocess.run([executable, "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw", "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=3, creationflags=0x08000000 if os.name == "nt" else 0, check=True)
                row = next(csv.reader(completed.stdout.splitlines()))
                def number(text):
                    try:
                        n = float(text.strip())
                        return n if math.isfinite(n) else None
                    except ValueError:
                        return None
                value["gpu"] = dict(zip(("name", "memory_total_mib", "memory_used_mib", "utilization_percent", "temperature_c", "power_w"),
                                         [row[0].strip()[:100], *[number(s) for s in row[1:6]]], strict=True))
            except Exception:
                pass
        with self.lock:
            self.value = value

    def snapshot(self):
        with self.lock:
            return dict(self.value)


class Manager:
    def __init__(self, root: Path, *, job_factory=WindowsJob, context=None):
        self.root = root
        self.context = context or multiprocessing.get_context("spawn")
        self.job = job_factory()
        self.lock = threading.RLock()
        self.send_lock = threading.Lock()
        self.capacity = threading.BoundedSemaphore(16)
        self.pending = {}
        self.sender = self.receiver = None
        self.last_health = 0.0
        self.state_file = root / "supervisor-state.json"
        self.desired = True
        self.last_error = ""
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                if type(data.get("desired_running")) is not bool:
                    raise ValueError("invalid desired state")
                self.desired = data["desired_running"]
            except Exception:
                self.desired = False
                self.last_error = "state_file_invalid"
        self.worker = None
        self.worker_started = 0.0
        self.next_start = 0.0
        self.started = time.monotonic()
        self.restarts = 0
        self.generation = 0
        self.state = "starting" if self.desired else "stopped"
        self.health = {}
        self.health_failures = 0
        self.last_exit = None
        self.events = deque(maxlen=30)
        self.host = HostMetrics()
        self.stop_event = threading.Event()

    def _persist(self):
        temp = self.state_file.with_suffix(".tmp")
        with temp.open("w") as stream:
            json.dump({"desired_running": self.desired}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, self.state_file)

    def _event(self, event):
        self.events.append({"time": time.time(), "event": event})

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        gate = self.context.Event()
        incoming, sender = self.context.Pipe(duplex=False)
        receiver, outgoing = self.context.Pipe(duplex=False)
        worker = self.context.Process(target=worker_entry, args=(str(self.root), gate, incoming, outgoing), daemon=True)
        try:
            worker.start()
        except Exception:
            for channel in (incoming, outgoing, sender, receiver):
                channel.close()
            worker.close()
            raise
        incoming.close()
        outgoing.close()
        try:
            self.job.assign(worker.pid)
        except Exception:
            worker.terminate()
            worker.join(5)
            worker.close()
            sender.close()
            receiver.close()
            raise
        self.worker = worker
        self.sender, self.receiver = sender, receiver
        self.worker_started = time.monotonic()
        self.generation += 1
        self.health = {}
        self.health_failures = 0
        self.last_health = 0.0
        self.state = "starting"
        self.last_error = ""
        gate.set()
        threading.Thread(target=self._receive, args=(worker, receiver), daemon=True, name="worker-replies").start()
        self._event("worker_started")

    def _receive(self, worker, receiver):
        try:
            while True:
                identifier, data = receiver.recv()
                with self.lock:
                    if worker is not self.worker:
                        return
                    if identifier == "health":
                        if isinstance(data, dict) and data.get("ok") is True and data.get("revision") == REVISION:
                            self.health, self.state, self.last_health = data, "ready", time.monotonic()
                    elif identifier == "fatal":
                        if data in {"model_integrity_failed", "cuda_unavailable", "checkpoint_unavailable", "worker_start_failed", "worker_exited"}:
                            self.last_error = data
                    else:
                        future = self.pending.pop(identifier, None)
                        if future and not future.done():
                            if isinstance(data, bytes) and len(data) <= MAX_BYTES:
                                future.set_result(data)
                            else:
                                future.set_exception(RuntimeError("worker_unavailable"))
        except (EOFError, OSError, TypeError, ValueError):
            pass

    def _close_channels(self):
        for channel in (self.sender, self.receiver):
            if channel:
                channel.close()
        self.sender = self.receiver = None
        for future in self.pending.values():
            if not future.done():
                future.set_exception(RuntimeError("worker_unavailable"))
        self.pending.clear()

    def _stop(self):
        self.state = "stopping"
        if self.worker:
            self.job.terminate()
            self.worker.join(5)
            if self.worker.is_alive():
                raise RuntimeError("worker_stop_failed")
            self.last_exit = self.worker.exitcode
            self.worker.close()
            self.worker = None
        self._close_channels()
        self.health = {}
        self.generation += 1
        self.state = "stopped"
        self._event("worker_stopped")

    def control(self, action):
        if action not in {"start", "stop", "restart"}:
            raise ValueError("invalid_operation")
        with self.lock:
            self.desired = action != "stop"
            self._persist()
            if action in {"stop", "restart"}:
                self._stop()
            if self.desired:
                self.next_start = 0
                self._start()
            return {"ok": True, "desired_running": self.desired, "worker_state": self.state}

    def inspect(self, body):
        with self.lock:
            if self.state != "ready":
                raise RuntimeError("worker_unavailable")
            if not self.desired:
                raise RuntimeError("worker_unavailable")
            if json.loads(body) == {"op": "health"}:
                return json.dumps(self.health).encode()
        if not self.capacity.acquire(blocking=False):
            return failure_body("detector_busy")
        identifier = secrets.token_hex(16)
        try:
            future = Future()
            with self.lock:
                sender = self.sender
                if sender is None:
                    raise RuntimeError("worker_unavailable")
                self.pending[identifier] = future
            if not self.send_lock.acquire(timeout=3):
                return failure_body("detector_busy")
            try:
                sender.send((identifier, body))
            finally:
                self.send_lock.release()
            return future.result(timeout=27)
        except FutureTimeoutError:
            return failure_body("inspection_timeout")
        finally:
            with self.lock:
                self.pending.pop(identifier, None)
            self.capacity.release()

    def snapshot(self):
        with self.lock:
            return {"ok": True,
                    "supervisor": {"state": "running", "desired_running": self.desired,
                        "uptime_seconds": round(time.monotonic()-self.started), "restarts": self.restarts,
                        "generation": self.generation, "last_exit_code": self.last_exit, "last_error": self.last_error},
                    "worker": {"state": self.state, "pid": self.worker.pid if self.worker else None,
                        "model": "openai/privacy-filter", "revision": REVISION, "device": "cuda",
                        "weights_verified": self.health.get("weights_verified", False),
                        "metrics": self.health.get("metrics", {})},
                    "host": self.host.snapshot(), "events": list(self.events)}

    def tick(self):
        with self.lock:
            if self.worker and not self.worker.is_alive():
                self.last_exit = self.worker.exitcode
                self.worker.close()
                self.worker = None
                self._close_channels()
                self.health = {}
                if self.desired:
                    self.restarts += 1
                    self.next_start = time.monotonic()+30
                    self.state = "retrying"
                    self.last_error = self.last_error or "worker_exited"
                    self._event("worker_exited")
                else:
                    self.state, self.last_error = "stopped", ""
            if not self.desired and self.worker:
                self._stop()
            if self.desired and self.worker is None and time.monotonic() >= self.next_start:
                try:
                    self._start()
                except Exception:
                    self.state, self.last_error = "retrying", "worker_start_failed"
                    self.next_start = time.monotonic()+30
            if self.worker:
                now = time.monotonic()
                lost_health = self.last_health and now-self.last_health > 10
                never_ready = not self.last_health and now-self.worker_started > 120
                stalled = self.health.get("metrics", {}).get("active_seconds", 0) > 90
                if lost_health or never_ready or stalled:
                    self._stop()
                    self.restarts += 1
                    self.state, self.last_error = "retrying", "worker_health_timeout"
                    self.next_start = now+30

    def run(self):
        while not self.stop_event.wait(1):
            try:
                self.tick()
            except Exception:
                with self.lock:
                    self.last_error = "supervision_error"

    def metrics_loop(self):
        while not self.stop_event.is_set():
            with suppress(Exception):
                self.host.sample()
            self.stop_event.wait(5)

    def close(self):
        self.stop_event.set()
        with self.lock:
            try:
                self._stop()
            finally:
                self.job.close()


def make_server(manager, public_token, admin_token, port):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *args):
            pass

        def reply(self, payload, status=200):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            try:
                if self.path not in {"/v1/inspect", "/admin/v1/status", "/admin/v1/control"}:
                    self.reply({"ok": False, "error": "not_found"}, 404)
                    return
                token = public_token if self.path == "/v1/inspect" else admin_token
                provided = self.headers.get("Authorization", "")
                if not provided.isascii() or not hmac.compare_digest(provided, "Bearer " + token):
                    self.reply({"ok": False, "error": "not_authorized"}, 401)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                limit = MAX_BYTES if self.path == "/v1/inspect" else 1024
                if self.headers.get("Transfer-Encoding") or not 0 < length <= limit:
                    self.reply({"ok": False, "error": "invalid_request"}, 400)
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    return
                if self.path == "/v1/inspect":
                    self.reply(manager.inspect(body))
                elif self.path == "/admin/v1/status":
                    if json.loads(body) != {}:
                        raise ValueError("invalid_request")
                    self.reply(manager.snapshot())
                else:
                    request = json.loads(body)
                    if not isinstance(request, dict) or set(request) != {"action"}:
                        raise ValueError("invalid_request")
                    self.reply(manager.control(request["action"]))
            except (ValueError, TypeError):
                self.reply({"ok": False, "error": "invalid_request"}, 400)
            except Exception:
                with suppress(OSError):
                    self.reply({"ok": False, "error": "detector_unavailable"}, 503)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            pass

    return Server(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    public_token = read_token(root / "remote-token")
    admin_token = read_token(root / "remote-admin-token")
    if hmac.compare_digest(public_token, admin_token):
        raise SystemExit("separate management credentials required")
    manager = Manager(root)
    threading.Thread(target=manager.run, daemon=True, name="model-supervisor").start()
    threading.Thread(target=manager.metrics_loop, daemon=True, name="host-metrics").start()
    try:
        with make_server(manager, public_token, admin_token, args.port) as server:
            server.serve_forever(poll_interval=.5)
    finally:
        manager.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit("privacy supervisor: startup failed") from None
