#!/usr/bin/env python3
"""Owner-only, offline Privacy Filter service. Never logs request/response text."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socketserver
import stat
import threading
import time
from collections import OrderedDict
from contextlib import suppress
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--device", choices=("cpu", "mps"), default="cpu")
    parser.add_argument("--context", type=int, default=1024)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["OPF_MOE_TRITON"] = "0"
    checkpoint = Path(args.checkpoint).resolve(strict=True)
    if not (checkpoint / "config.json").is_file():
        raise SystemExit("privacy service: checkpoint unavailable")
    import torch
    from opf import OPF
    torch.set_num_threads(4)
    model = OPF(model=checkpoint, device=args.device, context_window_length=args.context)
    model.redact("This is a synthetic readiness check.")
    cache: OrderedDict[str, list] = OrderedDict()
    chunks: OrderedDict[str, list] = OrderedDict()
    model_lock = threading.Lock()
    identity = {"model": "openai/privacy-filter", "revision": args.revision,
                "device": args.device}

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(10)
            try:
                if hasattr(self.connection, "getpeereid") and self.connection.getpeereid()[0] != os.getuid():
                    return
                raw = self.rfile.readline(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES or not raw.endswith(b"\n"):
                    raise ValueError("invalid request")
                request = json.loads(raw)
                op = request.get("op")
                if op == "health" and set(request) == {"op"}:
                    response = {"ok": True, **identity}
                elif op == "detect" and set(request) == {"op", "text"}:
                    text = request["text"]
                    if not isinstance(text, str) or len(text) > MAX_CHARS:
                        raise ValueError("invalid input")
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    started = time.monotonic()
                    if not model_lock.acquire(timeout=2):
                        raise TimeoutError("busy")
                    try:
                        if digest in cache:
                            rows = cache[digest]
                            cache.move_to_end(digest)
                        else:
                            rows = detect_chunks(model, text, chunks)
                            cache[digest] = rows
                            if len(cache) > 256:
                                cache.popitem(last=False)
                    finally:
                        model_lock.release()
                    response = {"ok": True, "sha256": digest, "spans": rows,
                                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                                **identity}
                else:
                    raise ValueError("invalid operation")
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
