"""Installer regressions run in an empty tree with fake tooling and a synthetic CLI."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest


def tool(path, code):
    path.write_text("#!/bin/bash\nset -eu\n" + code + "\n")
    path.chmod(0o700)


@pytest.fixture
def isolated(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    root = tmp_path / "candidate with spaces"
    (tmp_path / "scripts").mkdir()
    (tmp_path / "src/openchronicle").mkdir(parents=True)
    for name in ("install.sh", "pyproject.toml", "scripts/install-macos-app.sh"):
        shutil.copyfile(name, tmp_path / name)
    for name in ("open", "pkill", "security", "xcode-select", "curl", "wget", "uv", "pgrep",
                 "xattr", "codesign", "swiftc", "ditto", "sw_vers", "uname", "python3"):
        tool(tools / name, 'echo "$0" >> "$TRACE"; exit 93')
    tool(tmp_path / "scripts/build-macos-app.sh", 'echo build >> "$TRACE"; exit 94')
    env = dict(HOME=os.environ["HOME"], PATH=f"{tools}:/usr/bin:/bin",
               OPENCHRONICLE_INSTALL_HOME=str(root), OPENCHRONICLE_APP_INSTALL_DIR=str(tmp_path),
               TRACE=str(tmp_path / "trace"), OPENCHRONICLE_ROOT=str(tmp_path / "unrelated"))

    def run(app=False):
        args = ["scripts/install-macos-app.sh"] if app else [
            "install.sh", "--no-client-config", "--bin-dir", str(tools)
        ]
        return subprocess.run(["/bin/bash", *args], capture_output=True, text=True, env=env,
                              cwd=tmp_path, timeout=10)

    return run, tools, root


@pytest.mark.parametrize("target", ["venv", "state", "shim", "broken-root", "broken-shim",
                                    "app", "broken-app"])
def test_existing_install_is_untouched_before_bootstrap(isolated, tmp_path, target):
    run, tools, root = isolated
    dest = {"venv": root / "venv/bin/python", "state": root / "config.toml",
            "shim": tools / "openchronicle", "app": tmp_path / "OpenChronicle.app",
            "root": root}[target.removeprefix("broken-")]
    dest.parent.mkdir(parents=True, exist_ok=True)
    if target.startswith("broken-"):
        dest.symlink_to(tmp_path / "absent")
    elif target == "app":
        dest.mkdir()
        (dest / "signature").write_text("unchanged")
    else:
        dest.write_text("unchanged")
    result = run(app=target.endswith("app"))
    assert result.returncode != 0 and "refusing to replace" in result.stderr.lower()
    assert not (tmp_path / "trace").exists()
    if target.startswith("broken-"):
        assert dest.is_symlink() and not dest.exists()
    elif target == "app":
        assert (dest / "signature").read_text() == "unchanged"
    else:
        assert dest.read_text() == "unchanged"


def test_live_app_blocks_build_and_kill(isolated, tmp_path):
    run, tools, _ = isolated
    tool(tools / "pgrep", "exit 0")
    result = run(app=True)
    assert result.returncode != 0 and "is running" in result.stderr
    assert not (tmp_path / "trace").exists()


def test_fresh_cli_install_uses_locked_dependencies_and_isolated_status(isolated, tmp_path):
    run, tools, root = isolated
    for binary, output in {"uname": "Darwin", "sw_vers": "15.0", "python3": "3.12.0",
                           "swiftc": "ok", "xcode-select": "ok"}.items():
        tool(tools / binary, f"echo {output}")
    tool(tools / "uv", r'''
[[ "$OPENCHRONICLE_ROOT" == "$OPENCHRONICLE_INSTALL_HOME" ]]
case "$1" in
  venv)
    mkdir -p "$2/bin"
    printf '#!/bin/bash\nset -eu\ncat >/dev/null\ntest "$OPENCHRONICLE_ROOT" = "$OPENCHRONICLE_INSTALL_HOME"\nmkdir -p "$OPENCHRONICLE_ROOT/runtime"\necho compile "$OPENCHRONICLE_ROOT" >> "$TRACE"\n' > "$2/bin/python"
    printf '#!/bin/bash\necho "$OPENCHRONICLE_ROOT $*" >> "$TRACE"\n' > "$2/bin/openchronicle"
    chmod +x "$2/bin/"* ;;
  export)
    [[ "$*" == *--frozen* && "$*" == *--no-dev* && "$*" == *--no-emit-project* ]]
    echo SYNTHETIC ;;
  pip)
    if [[ "$*" == *--require-hashes* ]]; then
      [[ "$(cat)" == SYNTHETIC ]]
      echo hashes >> "$TRACE"
    else
      [[ "$*" == *--no-deps* ]]
      echo package >> "$TRACE"
    fi ;;
  *) exit 1 ;;
esac''')
    result = run()
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "trace").read_text().splitlines() == [
        "hashes", "package", f"compile {root}", f"{root} status --json --no-model-checks",
    ]
    assert (tools / "openchronicle").stat().st_mode & 0o100
    assert not (tmp_path / "unrelated").exists()
    assert (root / "runtime").is_dir()
    # Invoke a fresh shell outside the install directory without inheriting
    # the installer's environment. Preserve an explicit per-command override.
    for override in (None, "", str(tmp_path / "explicit override")):
        env = dict(HOME=os.environ["HOME"], TRACE=str(tmp_path / "trace"), PATH="/usr/bin:/bin")
        if override is not None:
            env["OPENCHRONICLE_ROOT"] = override
        subprocess.run([str(tools / "openchronicle"), "status"], env=env,
                       check=True, cwd=tools, timeout=5)
        assert (tmp_path / "trace").read_text().splitlines()[-1] == f"{override or root} status"


def test_lock_covers_direct_runtime_imports():
    lock = tomllib.loads(Path("uv.lock").read_text())
    project = next(item for item in lock["package"] if item["name"] == "openchronicle")
    direct = {dep["name"] for dep in project["dependencies"]}
    assert {"starlette", "tokenizers", "cryptography", "litellm", "mcp"} <= direct
    assert direct <= {item["name"] for item in lock["package"]}


def test_generate_corpus_offline_is_deterministic(tmp_path):
    dest = tmp_path / "synthetic.json"
    args = [sys.executable, "scripts/privacy-chinese-eval.py", "--generate", str(dest)]
    subprocess.run(args, check=True, timeout=10)
    first = dest.read_bytes()
    assert len(json.loads(first)) == 360
    subprocess.run(args, check=True, timeout=10)
    assert dest.read_bytes() == first
