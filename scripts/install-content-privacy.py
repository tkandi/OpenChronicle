#!/usr/bin/env python3
"""Install the pinned local model and its owner-only launchd service.

This deliberately does not enable capture.content_privacy_enabled: enable it
only after the synthetic benchmark and end-to-end checks have passed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

OPF_COMMIT = "f7f00ca7fb869683eb732c010299d901457f19c3"
MODEL_REVISION = "7ffa9a043d54d1be65afb281eddf0ffbe629385b"
MODEL_SHA256 = "9c262cbe68a0c8a50590a648ef8341a2b7d3be1fa11dfb79893fe0b03ce57b5c"
LABEL = "com.openchronicle.content-privacy"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.home() / ".openchronicle")
    parser.add_argument("--device", choices=("cpu", "mps"), default="cpu")
    parser.add_argument("--install-service", action="store_true")
    parser.add_argument("--existing-runtime", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin":
        raise SystemExit("This installer is for macOS.")
    os.umask(0o077)
    root = args.root.expanduser().resolve()
    runtime = root / "privacy-runtime"
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(runtime, 0o700)
    python = runtime / "venv" / "bin" / "python"
    env = dict(os.environ, HF_HUB_DISABLE_XET="1", HF_HUB_DOWNLOAD_TIMEOUT="60",
               TIKTOKEN_CACHE_DIR=str(runtime / "tokenizer-cache"))
    if not args.existing_runtime:
        if not python.exists():
            subprocess.run(["uv", "venv", str(runtime / "venv"), "--python", "3.12"], check=True)
        subprocess.run(["uv", "pip", "install", "--python", str(python),
                        f"git+https://github.com/openai/privacy-filter.git@{OPF_COMMIT}",
                        "torch==2.14.1", "numpy==2.5.3", "safetensors==0.8.0",
                        "tiktoken==0.14.0", "huggingface-hub==2.1.1"], check=True, env=env)
        code = ("from huggingface_hub import snapshot_download; import tiktoken; "
                f"snapshot_download('openai/privacy-filter', revision={MODEL_REVISION!r}, "
                f"local_dir={str(runtime / 'checkpoint')!r}, allow_patterns=['original/*'], max_workers=1); "
                "tiktoken.get_encoding('o200k_base')")
        subprocess.run([str(python), "-c", code], check=True, env=env)
    weights = runtime / "checkpoint" / "original" / "model.safetensors"
    digest = hashlib.sha256()
    with weights.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != MODEL_SHA256:
        raise SystemExit("Checkpoint checksum mismatch; service was not installed.")
    manifest = {"repository": "openai/privacy-filter", "revision": MODEL_REVISION,
                "sha256": MODEL_SHA256, "bytes": weights.stat().st_size, "opf_commit": OPF_COMMIT}
    (runtime / "model-manifest.json").write_text(json.dumps(manifest, indent=2))
    freeze = subprocess.check_output(["uv", "pip", "freeze", "--python", str(python)], text=True)
    (runtime / "requirements.lock").write_text(freeze)
    source = Path(__file__).with_name("content-privacy-service.py")
    shutil.copy2(source, runtime / "service.py")
    if not args.install_service:
        print("Pinned runtime prepared; content filtering has not been enabled.")
        return
    (root / "runtime").mkdir(exist_ok=True, mode=0o700)
    logs = runtime / "logs"
    logs.mkdir(exist_ok=True, mode=0o700)
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / f"{LABEL}.plist"
    job = {"Label": LABEL,
           "ProgramArguments": [str(python), str(runtime / "service.py"),
               "--checkpoint", str(weights.parent), "--socket", str(root / "runtime" / "content-privacy.sock"),
               "--revision", MODEL_REVISION, "--device", args.device],
           "EnvironmentVariables": {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
               "TIKTOKEN_CACHE_DIR": str(runtime / "tokenizer-cache"), "OPF_MOE_TRITON": "0"},
           "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
           "ProcessType": "Background", "Nice": 10, "LowPriorityIO": True,
           "StandardOutPath": str(logs / "service.stdout.log"),
           "StandardErrorPath": str(logs / "service.stderr.log")}
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    for _ in range(30):
        state = subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if state.returncode != 0:
            break
        time.sleep(0.1)
    plist.write_bytes(plistlib.dumps(job))
    os.chmod(plist, 0o600)
    for attempt in range(5):
        launched = subprocess.run(["launchctl", "bootstrap", domain, str(plist)],
                                  capture_output=True, check=False)
        if launched.returncode == 0:
            break
        time.sleep(attempt + 1)
    else:
        raise SystemExit("Model service registration failed; capture configuration remains unchanged.")
    print(f"Local {args.device} model service installed. Capture configuration is unchanged.")


if __name__ == "__main__":
    main()
