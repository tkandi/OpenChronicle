# Rebuilding and protecting a runtime

Use an empty directory and a dedicated data root for candidate builds. Keep the normal login HOME on macOS. Avoid starting the daemon, MCP server, menu app, browsers, capture helpers, privacy detector and model services during offline checks. Keep client configuration and credentials out of the environment. Use an isolated process with outbound networking disabled and fixture-only local transports for regression tests.

## Two dependency profiles

* The development lock is `uv.lock`. Use a supported interpreter and an empty virtual environment. The macOS arm64 development profile is tested with CPython 3.11. This lock also supplies the hash-checked dependencies for a fresh CLI install.
* `scripts/runtime-macos-py312.txt` pins the public runtime packages for the validated CPython 3.12 arm64 compatibility profile. It includes optional packages present in that environment. It is a separate version set. Keep it separate from the development lock. Use a verified local cache or an approved package source. The list records versions only and does not authenticate distributions.
* The project wheel supplies the queue transport adapter, prompts, console assets and helper sources. It does not supply a queue service, model, tokenizer data, detector environment, signed menu app, installed helpers, private keys, configuration, databases or user history. Preserve those independently. Check the actual interpreter, packaged dependencies, signatures and launchers before any later migration.

Example offline build from a clean checkout with prefilled caches. Set `WORK` to a new private, absolute directory outside the checkout. This sequence never runs the installer.

```bash
export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
export OPENCHRONICLE_ROOT="${WORK:?}/data"
uv lock --check --offline --default-index https://mirrors.aliyun.com/pypi/simple/
UV_PROJECT_ENVIRONMENT="$WORK/dev" uv sync --frozen --offline --no-install-project --python 3.11
uv build --offline --out-dir "$WORK/dist"
uv venv --offline --python 3.12 "$WORK/compat"
uv pip install --offline --python "$WORK/compat/bin/python" -r scripts/runtime-macos-py312.txt
for profile in dev compat
do
  uv pip install --offline --no-deps --python "$WORK/$profile/bin/python" "$WORK"/dist/*.whl
  uv pip check --offline --python "$WORK/$profile/bin/python"
done
```

Build from tracked sources. Check package hashes, both sets of prompts, Swift sources, static files, the command entry point and the absence of generated binaries or private files. For source tests set `PYTHONPATH=src`. For wheel tests clear `PYTHONPATH` and check module origins. Use synthetic inputs and mock every downstream service. Keep reports outside the checkout.

## Installation boundaries

The CLI installer reserves a **new** install root and refuses an existing launcher, including a dangling symlink. Choose an unused absolute `OPENCHRONICLE_INSTALL_HOME`, a separate `--bin-dir` and `--no-client-config` for a custom destination. The installer binds compilation and verification to that root. The generated launcher defaults to the same root. An explicit nonempty `OPENCHRONICLE_ROOT` overrides it at runtime. Check the environment before invoking the launcher.

The app installer refuses an existing app or running instance. On a clean install it verifies the staged signature before publishing and opening the app. Neither installer is an in-place updater. Keep any managed shim, app signing identity, service registration and client transport intact. If a preflight check fails, inspect the conflicting path. Use a new target for another attempt.

## Recovery checks

Before a separately approved migration, record the old entry points, dependency versions, helper identities, app signature and service configuration. Plan a consistent database and private-state snapshot, including encryption material through its authorized mechanism. A source bundle cannot restore these. Validate an isolated copy first. Stop a failed candidate before restoring the previous matched runtime and state. Check pending counts, scan cursors, receipts, privacy revision and queue idempotency before allowing writes again. Do not start two collectors against the same data root.
