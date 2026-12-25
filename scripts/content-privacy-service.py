#!/usr/bin/env python3
"""Owner-only, offline Privacy Filter service. Never logs request/response text."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import signal
import socketserver
import stat
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BYTES = 2_000_000
MAX_CHARS = 100_000
LABELS = {"account_number", "private_address", "private_email", "private_person",
          "private_phone", "private_url", "private_date", "secret"}


def core_ranges(text: str):
    """Stable groups of lines, splitting long lines without dropping any text."""
    start = end = 0
    for line in text.splitlines(keepends=True):
        if end > start and end - start + len(line) > 3072:
            yield start, end
            start = end
        while len(line) > 3072:
            yield end, end + 3072
            end += 3072
            start = end
            line = line[3072:]
        end += len(line)
    if end > start:
        yield start, end


def detect_chunks(model, text: str, cache: OrderedDict, *, budget: float = 20):
    """Cache exact contextual windows in RAM; return only a complete result.

    Offsets are always relative to the original request. Overlap protects
    boundary entities. Cold long requests may need a retry after warming the
    cache; an incomplete inspection never returns partial spans as success.
    """
    started = time.monotonic()
    spans = []
    for start, end in core_ranges(text):
        if time.monotonic() - started > budget:
            raise TimeoutError("inspection budget exhausted")
        left, right = max(0, start - 512), min(len(text), end + 512)
        window = text[left:right]
        key = hashlib.sha256(window.encode()).hexdigest()
        if key in cache:
            rows = cache[key]
            cache.move_to_end(key)
        else:
            result = model.redact(window)
            if result.warning or result.text != window:
                raise ValueError("tokenizer round trip")
            rows = [(s.start, s.end, s.label) for s in result.detected_spans]
            if any(label not in LABELS or not 0 <= a < b <= len(window) for a, b, label in rows):
                raise ValueError("invalid spans")
            cache[key] = rows
            if len(cache) > 2048:
                cache.popitem(last=False)
        for a, b, label in rows:
            a, b = max(start, left + a), min(end, left + b)
            if a < b:
                if spans and spans[-1]["end"] == a and a == start and spans[-1]["label"] == label:
                    spans[-1]["end"] = b
                else:
                    spans.append({"start": a, "end": b, "label": label})
    return spans


class Detector:
    """Serialize GPU misses; serve already inspected hashes without GPU waiting."""

    def __init__(self, model, identity: dict, *, lock_wait: float = 2):
        self.model = model
        self.identity = identity
        self.lock_wait = lock_wait
        self.model_lock = threading.Lock()
        self.cache_lock = threading.Lock()
        self.cache: OrderedDict[str, list] = OrderedDict()
        self.chunks: OrderedDict[str, list] = OrderedDict()
        self.metrics = dict(requests=0, cache_hits=0, busy=0, timeouts=0, failures=0)
        self.active_started = None

    def cached(self, digest):
        with self.cache_lock:
            if digest in self.cache:
                self.cache.move_to_end(digest)
                self.metrics["cache_hits"] += 1
                return self.cache[digest]
        return None

    def failure(self, code, metric):
        with self.cache_lock:
            self.metrics[metric] += 1
        return {"ok": False, "error": code, **self.identity}

    def inspect(self, raw):
        try:
            request = json.loads(raw)
            op = request.get("op")
            if op == "health" and set(request) == {"op"}:
                with self.cache_lock:
                    metrics = dict(self.metrics)
                    metrics["active_seconds"] = round(time.monotonic()-self.active_started, 2) if self.active_started else 0
                return {"ok": True, **self.identity, "metrics": metrics}
            if op != "detect" or set(request) != {"op", "text"}:
                raise ValueError("invalid operation")
            text = request["text"]
            if not isinstance(text, str) or len(text) > MAX_CHARS:
                raise ValueError("invalid input")
            digest = hashlib.sha256(text.encode()).hexdigest()
            started = time.monotonic()
            with self.cache_lock:
                self.metrics["requests"] += 1
            rows = self.cached(digest)
            cache_hit = rows is not None
            if rows is None:
                if not self.model_lock.acquire(timeout=self.lock_wait):
                    return self.failure("detector_busy", "busy")
                try:
                    rows = self.cached(digest)
                    cache_hit = rows is not None
                    if rows is None:
                        with self.cache_lock:
                            self.active_started = time.monotonic()
                        rows = detect_chunks(self.model, text, self.chunks)
                        with self.cache_lock:
                            self.cache[digest] = rows
                            if len(self.cache) > 256:
                                self.cache.popitem(last=False)
                finally:
                    with self.cache_lock:
                        self.active_started = None
                    self.model_lock.release()
            return {"ok": True, "sha256": digest, "spans": rows,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "cache_hit": cache_hit, **self.identity}
        except TimeoutError:
            return self.failure("inspection_timeout", "timeouts")
        except Exception:
            return self.failure("inspection_failed", "failures")


def load_detector(checkpoint, revision, device, context=1024):
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["OPF_MOE_TRITON"] = "0"
    checkpoint = Path(checkpoint).resolve(strict=True)
    if not (checkpoint / "config.json").is_file():
        raise RuntimeError("checkpoint_unavailable")
    import torch
    from opf import OPF
    torch.set_num_threads(4)
    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("cuda_unavailable")
    model = OPF(model=checkpoint, device=device, context_window_length=context)
    model.redact("This is a synthetic readiness check.")
    return Detector(model, {"model": "openai/privacy-filter", "revision": revision,
                           "device": device, "protocol": "opf-spans-v1", "offset_unit": "unicode_codepoint"})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", required=True)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--socket")
    transport.add_argument("--http-port", type=int)
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--device", choices=("cpu", "mps", "cuda"), default="cpu")
    parser.add_argument("--context", type=int, default=1024)
    args = parser.parse_args()
    token = None
    if args.http_port:
        if not args.token_file:
            raise SystemExit("privacy service: token file required")
        token = args.token_file.read_text().strip()
        import re
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
            raise SystemExit("privacy service: invalid token")
    os.umask(0o077)
    inspect = load_detector(args.checkpoint, args.revision, args.device, args.context).inspect

    if args.http_port:
        class HTTPHandler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    if self.path != "/v1/inspect":
                        self.send_error(404)
                        return
                    if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                        self.send_error(401)
                        return
                    length = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get("Transfer-Encoding") or not 0 < length <= MAX_BYTES:
                        self.send_error(413)
                        return
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        return
                    body = json.dumps(inspect(raw)).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except Exception:
                    return

        class HTTPServer(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        # TLS is terminated by private Tailscale Serve. No LAN/public listener.
        with HTTPServer(("127.0.0.1", args.http_port), HTTPHandler) as server:
            server.serve_forever(poll_interval=0.5)
        return

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(10)
            try:
                if hasattr(self.connection, "getpeereid") and self.connection.getpeereid()[0] != os.getuid():
                    return
                raw = self.rfile.readline(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES or not raw.endswith(b"\n"):
                    raise ValueError("invalid request")
                response = inspect(raw)
            except Exception:
                response = {"ok": False, "error": "inspection_failed"}
            with suppress(OSError, ValueError):
                self.wfile.write(json.dumps(response).encode() + b"\n")

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        request_queue_size = 16
        daemon_threads = True

        def handle_error(self, request, client_address):
            pass

    target = Path(args.socket)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.exists():
        info = target.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise SystemExit("privacy service: unsafe socket path")
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(target))
            except OSError:
                target.unlink()
            else:
                raise SystemExit("privacy service: already running")
    with Server(str(target), Handler) as server:
        os.chmod(target, 0o600)
        def stop(_sig, _frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            target.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("privacy service: startup failed") from None
