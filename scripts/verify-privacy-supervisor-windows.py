#!/usr/bin/env python3
"""Verify Job Object cleanup with a tiny synthetic child, never a GPU model."""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path


def child(gate, ready):
    if gate.wait(10):
        ready.set()
        time.sleep(20)  # Self-limits even if the lifetime guard is broken.


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--supervisor", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parent", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        raise SystemExit("Windows required")
    if args.parent:
        spec = importlib.util.spec_from_file_location("privacy_guard_candidate", args.supervisor)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        job = module.WindowsJob()
        ctx = multiprocessing.get_context("spawn")
        gate, ready = ctx.Event(), ctx.Event()
        worker = ctx.Process(target=child, args=(gate, ready))
        worker.start()
        job.assign(worker.pid)
        gate.set()
        if not ready.wait(8):
            raise RuntimeError("synthetic_child_not_ready")
        args.output.write_text(json.dumps({"child_pid": worker.pid, "assigned": True}))
        os._exit(0)  # Deliberate parent crash; the kernel must reap the child.
    marker = args.output.with_suffix(".child.json")
    completed = subprocess.run([sys.executable, __file__, "--supervisor", str(args.supervisor),
                                "--output", str(marker), "--parent"], timeout=20, check=False)
    if completed.returncode != 0 or not marker.exists():
        raise RuntimeError("guard_parent_failed")
    pid = json.loads(marker.read_text())["child_pid"]
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    reaped = False
    for _ in range(30):
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            reaped = True
            break
        code = w.DWORD()
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        if code.value != 259:
            reaped = True
            break
        time.sleep(.1)
    report = {"synthetic_only": True, "model_not_loaded": True, "job_assignment": True,
              "parent_crash_reaped_child": reaped}
    args.output.write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
    if not reaped:
        raise SystemExit(1)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
