"""OpenChronicle CLI — start / stop / pause / resume / status / mcp / writer."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, paths
from . import config as config_mod
from . import logger as logger_mod
from .capture_pause import clear_capture_pause, write_capture_pause
from .store import entries as entries_mod
from .store import fts, index_md

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Local-first screen-context memory for LLM agents.",
)
console = Console()


def _init(*, announce: bool = True) -> config_mod.Config:
    created = config_mod.write_default_if_missing()
    try:
        cfg = config_mod.load()
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="config.toml") from None
    paths.ensure_dirs()
    if created and announce:
        console.print(f"[green]Created default config at {paths.config_file()}[/green]")
    logger_mod.setup(console=False)
    return cfg


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid() -> int | None:
    try:
        pid = int(paths.pid_file().read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    return pid if _is_pid_alive(pid) else None


def _daemon_uptime() -> str:
    """Return a human-readable uptime string for the running daemon.

    Reads the PID file's mtime as a proxy for daemon start time (the
    daemon overwrites it on each launch). Returns ``"stopped"`` when
    the daemon is not running.
    """
    pid = _read_pid()
    if not pid:
        return "stopped"
    try:
        mtime = paths.pid_file().stat().st_mtime
        now = datetime.now().astimezone()
        delta = now - datetime.fromtimestamp(mtime).astimezone()
        h, r = divmod(int(delta.total_seconds()), 3600)
        m = r // 60
        if h >= 24:
            return f"{h // 24}d {h % 24}h"
        if h:
            return f"{h}h {m}m"
        return f"{m}m"
    except OSError:
        return "unknown"


def _last_capture_info() -> tuple[str | None, str | None]:
    """Return ``(timestamp, app_name)`` of the most recent capture buffer file.

    Returns ``(None, None)`` when the buffer directory is empty or missing.
    """
    capture = _capture_buffer_status()
    return capture["timestamp"], capture["app"]


def _health_status(pid: int | None, last_ts: str | None) -> tuple[str, str]:
    """Return ``(label, style)`` for daemon health.

    ``style`` is a Rich-style string suitable for ``console.print``.
    """
    if not pid:
        return "stopped", "red"
    if not last_ts:
        return "running (no captures yet)", "yellow"
    try:
        last = datetime.fromisoformat(last_ts)
        age = (datetime.now(last.tzinfo) - last).total_seconds()
    except (ValueError, TypeError):
        return "running", "green"
    if age < 300:  # 5 minutes
        return "healthy", "green"
    return "stale (no captures in >5m)", "yellow"


def _capture_buffer_status() -> dict:
    """Return one snapshot of the capture buffer and its newest record.

    ``status`` used to enumerate and sort the buffer twice. Keeping the file
    list in one helper matters on long-running installations with tens of
    thousands of capture records.
    """
    import sqlite3
    from contextlib import closing

    buf = paths.capture_buffer_dir()
    if buf.is_symlink():
        raise ValueError("unsafe capture buffer")
    names = set()
    if buf.exists():
        with os.scandir(buf) as directory:
            for item in directory:
                if item.name.endswith(".json") and item.is_file(follow_symlinks=False):
                    names.add(item.name[:-5])
    from .capture import library
    hot = len(names)
    try:
        archived = library.directory()
    except library.Unavailable:
        archived = None
    names.update(archived or ())
    # One covering-index pass, no history text or per-row file opens.
    try:
        db = paths.index_db()
        if db.exists():
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as conn:
                conn.execute("PRAGMA query_only=ON")
                indexed = {row[0] for row in conn.execute("SELECT id FROM captures")}
        else:
            indexed = set()
        stats = dict(indexed=len(indexed), index_only=len(indexed - names) if archived is not None else None,
                     unindexed=len(names - indexed))
    except (OSError, sqlite3.Error):
        stats = dict(indexed=None, index_only=None, unindexed=None)
    stats.update(hot=hot, archived=len(archived) if archived is not None else None)
    if not names:
        return dict(count=0, last_file=None, timestamp=None, app=None, **stats)
    from .timeline.aggregator import _stem_to_dt
    from .capture import catalog
    newest = None
    tied = []
    for name in names:
        stamp = _stem_to_dt(name)
        if stamp is None:
            continue
        if newest is None or stamp > newest:
            newest, tied = stamp, [name]
        elif stamp == newest:
            tied.append(name)
    # Only open the latest instant. Legacy non-timestamp names remain readable
    # when no timestamped captures exist.
    candidates = sorted(tied, reverse=True) if tied else [max(names)]
    timestamp, app_name = candidates[0], None
    latest = buf / (candidates[0] + ".json")
    for name in candidates:
        try:
            candidate = buf / (name + ".json")
            data = catalog.read(candidate)
            app_name = (data.get("window_meta") or {}).get("app_name")
            timestamp, latest = data["timestamp"], candidate
            break
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue

    return {
        **stats,
        "count": len(names),
        "last_file": latest.name,
        "timestamp": timestamp,
        "app": app_name,
    }


def _relative_capture_time(last_ts: str | None) -> str:
    if not last_ts:
        return "(none)"
    try:
        last_dt = datetime.fromisoformat(last_ts)
        age = max(0.0, (datetime.now(last_dt.tzinfo) - last_dt).total_seconds())
    except (ValueError, TypeError):
        return last_ts
    if age < 60:
        return "just now"
    if age < 3600:
        return f"{int(age // 60)}m ago"
    return f"{int(age // 3600)}h ago"


@contextlib.contextmanager
def _silence_model_console_output():
    """Keep machine-readable status JSON free of third-party log output."""
    previous_log_level = os.environ.get("LITELLM_LOG")
    os.environ["LITELLM_LOG"] = "ERROR"
    logger_names = ("LiteLLM", "LiteLLM Proxy", "LiteLLM Router", "httpx")
    logger_states: list[tuple[logging.Logger, bool, int]] = []
    litellm_module = None
    previous_suppress_debug_info = None

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            try:
                import litellm as litellm_module

                previous_suppress_debug_info = litellm_module.suppress_debug_info
                litellm_module.suppress_debug_info = True
            except ImportError:
                pass
            for name in logger_names:
                model_logger = logging.getLogger(name)
                logger_states.append((model_logger, model_logger.disabled, model_logger.level))
                model_logger.disabled = True
                model_logger.setLevel(logging.CRITICAL)
            yield
        finally:
            for model_logger, disabled, level in logger_states:
                model_logger.disabled = disabled
                model_logger.setLevel(level)
            if litellm_module is not None:
                litellm_module.suppress_debug_info = previous_suppress_debug_info
            if previous_log_level is None:
                os.environ.pop("LITELLM_LOG", None)
            else:
                os.environ["LITELLM_LOG"] = previous_log_level


def _status_payload(
    cfg: config_mod.Config,
    *,
    model_checks: bool,
    quiet_model_output: bool = False,
) -> dict:
    """Collect the status table's data in a stable machine-readable shape."""
    from . import content_privacy, pipeline_health
    pid = _read_pid()
    paused = paths.paused_flag().exists()
    from .capture import capacity
    capture_buffer = _capture_buffer_status()
    last_ts = capture_buffer["timestamp"]
    last_app = capture_buffer["app"]
    health_label, health_style = _health_status(pid, last_ts)
    privacy_state = content_privacy.status(cfg)
    if privacy_state["enabled"] and privacy_state["state"] != "ready":
        health_label, health_style = "content privacy blocked (inspection pending)", "yellow"
    elif privacy_state["enabled"] and privacy_state.get("pending", {}).get("count", 0):
        health_label, health_style = "recovering encrypted capture backlog", "yellow"

    sessions = {"total": 0, "reduced": 0, "ended": 0, "failed": 0}
    memory = {"active_files": 0, "dormant_files": 0, "entries": 0}
    timeline = {"blocks": 0, "last_end": None}
    with fts.cursor() as conn:
        from .session.store import classification_writes
        pending_writes = classification_writes(conn)
        sess_row = conn.execute(
            "SELECT COUNT(*), SUM(status='reduced'), SUM(status='ended'), SUM(status='failed')"
            " FROM sessions"
        ).fetchone()
        if sess_row:
            sessions = {
                "total": int(sess_row[0] or 0),
                "reduced": int(sess_row[1] or 0),
                "ended": int(sess_row[2] or 0),
                "failed": int(sess_row[3] or 0),
            }

        file_counts = {
            str(row[0]): int(row[1])
            for row in conn.execute(
                "SELECT status, COUNT(*) FROM files"
                " WHERE status IN ('active', 'dormant') GROUP BY status"
            ).fetchall()
        }
        total_entries = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        memory = {
            "active_files": file_counts.get("active", 0),
            "dormant_files": file_counts.get("dormant", 0),
            "entries": int(total_entries or 0),
            "last_written": conn.execute("SELECT max(timestamp) FROM entries").fetchone()[0],
        }

        tlb_row = conn.execute(
            "SELECT COUNT(*), MAX(end_time) FROM timeline_blocks"
        ).fetchone()
        if tlb_row:
            timeline = {
                "blocks": int(tlb_row[0] or 0),
                "last_end": tlb_row[1],
            }

    stages = ("timeline", "reducer", "classifier", "compact")
    ping_results: dict = {}
    if model_checks:
        output_context = (
            _silence_model_console_output()
            if quiet_model_output
            else contextlib.nullcontext()
        )
        with output_context:
            ping_results = _ping_stages(cfg, stages)

    models: dict[str, dict] = {}
    for stage in stages:
        model = cfg.model_for(stage)
        result = ping_results.get(stage)
        models[stage] = {
            "model": model.model,
            "checked": model_checks,
            "ok": result.ok if result is not None else None,
            "latency_ms": result.latency_ms if result is not None else None,
            "error": result.error if result is not None else None,
            "mocked": result.mocked if result is not None else False,
        }

    return {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(),
        "version": __version__,
        "root": str(paths.root()),
        "daemon": {
            "running": pid is not None,
            "pid": pid,
            "uptime": _daemon_uptime(),
        },
        "health": {
            "label": health_label,
            "state": {"green": "healthy", "yellow": "warning", "red": "error"}[
                health_style
            ],
        },
        "capture": {
            "state": "paused" if paused else ("active" if pid else "stopped"),
            "paused": paused,
        },
        "last_capture": {
            "timestamp": last_ts,
            "relative": _relative_capture_time(last_ts),
            "app": last_app,
            "file": capture_buffer["last_file"],
        },
        "capacity": capacity.latest(),
        "buffer": {
            **{k: capture_buffer.get(k) for k in ("indexed", "index_only", "unindexed", "hot", "archived")},
            "count": capture_buffer["count"],
            "last_file": capture_buffer["last_file"],
        },
        "sessions": sessions,
        "classification_writes": pending_writes,
        "memory": memory,
        "timeline": timeline,
        "models": models,
        "content_privacy": privacy_state,
        "pipeline_health": pipeline_health.read(cfg, live=privacy_state),
    }


def _format_model_payload(model_status: dict) -> str:
    if not model_status["checked"]:
        return "[dim]not checked[/dim]"
    if model_status["mocked"]:
        return "[dim]✓ mocked[/dim]"
    if model_status["ok"]:
        latency = model_status["latency_ms"]
        return f"[green]✓[/green] {latency} ms" if latency is not None else "[green]✓[/green] ok"
    error = model_status["error"] or "failed"
    return f"[red]✗[/red] {error}"


# ─── commands ─────────────────────────────────────────────────────────────

@app.command()
def start(
    foreground: bool = typer.Option(False, "--foreground", "-f", help="Run in this terminal."),
    capture_only: bool = typer.Option(False, "--capture-only", help="Skip the writer loop."),
) -> None:
    """Start the OpenChronicle daemon."""
    cfg = _init()
    pid = _read_pid()
    if pid:
        console.print(f"[yellow]Already running (pid {pid})[/yellow]")
        raise typer.Exit(1)

    from . import daemon

    if foreground:
        console.print("[bold]OpenChronicle starting in foreground[/bold] — Ctrl+C to stop.")
        daemon.run(cfg, capture_only=capture_only)
        return

    # Background: double-fork
    if os.fork() != 0:
        console.print("[green]OpenChronicle started in background.[/green]")
        console.print(f"Logs: {paths.logs_dir()}")
        return
    os.setsid()
    if os.fork() != 0:
        os._exit(0)
    # Redirect stdio to /dev/null. After dup2 the original fd is no longer
    # needed; closing it avoids leaking one descriptor per daemon start.
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    if devnull > 2:
        os.close(devnull)
    daemon.run(cfg, capture_only=capture_only)
    os._exit(0)


@app.command()
def stop() -> None:
    """Stop the daemon."""
    _init()
    pid = _read_pid()
    if not pid:
        console.print("[yellow]Daemon not running.[/yellow]")
        raise typer.Exit(1)
    os.kill(pid, signal.SIGTERM)
    console.print(f"[green]Sent SIGTERM to pid {pid}.[/green]")


@app.command()
def pause() -> None:
    """Pause capture (daemon stays up but skips captures)."""
    paths.ensure_dirs()
    write_capture_pause(datetime.now().isoformat().encode("utf-8"))
    console.print("[yellow]Capture paused.[/yellow]")


@app.command("privacy-console")
def privacy_console_command(
    url_only: bool = typer.Option(False, "--url-only", help="Print a single-use local login URL."),
) -> None:
    """Open the local privacy console with a short-lived owner login grant."""
    import webbrowser
    from .privacy_console import open_url
    cfg = _init(announce=False)
    url = open_url(cfg)
    if url_only:
        print(url)
    elif not webbrowser.open(url):
        raise typer.Exit(1)


@app.command()
def resume() -> None:
    """Resume capture."""
    clear_capture_pause()
    console.print("[green]Capture resumed.[/green]")


@app.command()
def status(
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit one machine-readable JSON object.",
    ),
    model_checks: bool = typer.Option(
        True,
        "--model-checks/--no-model-checks",
        help="Probe configured models (disable for fast local-only status).",
    ),
) -> None:
    """Show daemon status + memory stats."""
    cfg = _init(announce=not json_output)
    payload = _status_payload(
        cfg,
        model_checks=model_checks,
        quiet_model_output=json_output,
    )

    if json_output:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        return

    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_row("Version", payload["version"])
    table.add_row("Root", payload["root"])
    daemon = payload["daemon"]
    table.add_row(
        "Daemon",
        f"[green]running pid {daemon['pid']}[/green]" if daemon["running"] else "[red]stopped[/red]",
    )
    table.add_row("Uptime", daemon["uptime"])
    health = payload["health"]
    health_style = {"healthy": "green", "warning": "yellow", "error": "red"}[
        health["state"]
    ]
    table.add_row("Health", f"[{health_style}]{health['label']}[/{health_style}]")
    capture_state = payload["capture"]["state"]
    table.add_row(
        "Capture",
        f"[yellow]{capture_state}[/yellow]" if capture_state == "paused" else capture_state,
    )

    last_capture = payload["last_capture"]
    last_capture_text = last_capture["relative"]
    if last_capture["app"]:
        last_capture_text += f" ({last_capture['app']})"
    table.add_row("Last Capture", last_capture_text)

    buffer = payload["buffer"]
    last_file = buffer["last_file"] or "(none)"
    table.add_row("Buffer", f"{buffer['count']} files, last: {last_file}")
    if buffer.get("archived") is None or buffer.get("archived"):
        table.add_row("Archive", "unavailable" if buffer.get("archived") is None else
                      f"{buffer['hot']} hot, {buffer['archived']} archived (may overlap)")
    if capacity := payload.get("capacity"):
        table.add_row("Free space", f"{capacity['free']/1024**3:.1f} GiB ({capacity['level']})")
        if forecast := capacity.get("forecast"):
            table.add_row("Projected free (30/60/90 days)",
                          " / ".join(f"{forecast[k]['free']/1024**3:.1f}" for k in ("30","60","90")) + " GiB")
        if capacity.get("guard"):
            table.add_row("Retention hold", capacity.get("guard_reason") or "unknown")
        if totals := capacity.get("archive"):
            table.add_row("Archive check", f"{totals['archived']} tracked, "
                          f"{totals['missing_or_wrong_size']} missing or wrong size")
        if progress := capacity.get("verification"):
            table.add_row("Last verification", f"{progress['checked']} checked, {progress['remaining']} pending")
        if writes := capacity.get("writes"):
            table.add_row("New writes", f"{writes['records']} files, {writes['saved_bytes']} duplicate bytes avoided")
    table.add_row("Capture index", "unavailable" if buffer.get("index_only") is None else
                  f"{buffer['indexed']} indexed, {buffer['index_only']} index-only, {buffer['unindexed']} file-only")

    writes = payload["classification_writes"]
    if writes["operations"]:
        table.add_row("Unconfirmed writes", f"{writes['operations']} in {writes['sessions']} sessions, "
                      f"{writes['needs_review']} sessions need review ({writes['untracked']} legacy)")
    sessions = payload["sessions"]
    table.add_row(
        "Sessions",
        f"{sessions['total']} total ({sessions['reduced']} reduced, "
        f"{sessions['ended']} ended, {sessions['failed']} failed)",
    )
    memory = payload["memory"]
    table.add_row(
        "Memory",
        f"{memory['active_files']} active files, {memory['dormant_files']} dormant, "
        f"{memory['entries']} entries",
    )
    timeline = payload["timeline"]
    table.add_row(
        "Timeline",
        f"{timeline['blocks']} blocks, last end: {timeline['last_end'] or '(none)'}",
    )
    privacy = payload.get("content_privacy", {})
    if privacy.get("state") == "disabled":
        table.add_row("Content privacy", "disabled")
    queue = privacy.get("pending", {})
    if queue.get("unavailable"):
        table.add_row("Encrypted queue", "History unavailable")
    elif queue:
        table.add_row("Encrypted queue", f"{queue['count']} pending; retention {queue['retention_hours']}h; "
                      f"{queue['expiring_within_6h']} expire within 6h")
        table.add_row("Capture losses", f"{queue['expired']} expired, {queue['evicted']} capacity evictions")
    for alert in payload.get("pipeline_health", {}).get("alerts", []):
        if alert["code"] != "records_lost":  # Cumulative counters are listed above.
            table.add_row("Attention", alert["message"])

    for stage in ("timeline", "reducer", "classifier", "compact"):
        model = payload["models"][stage]
        table.add_row(
            f"Model ({stage})",
            f"{model['model']}   {_format_model_payload(model)}",
        )

    console.print(table)


def _ping_stages(cfg: config_mod.Config, stages: tuple[str, ...]) -> dict:
    """Probe each stage's configured model, deduping identical configs.

    Returns a dict keyed by stage name -> PingResult. Pings run in parallel
    so a single hung provider can't stretch the wait past the per-call
    timeout.
    """
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from .writer.llm import PingResult, ping_stage

    # Dedup by (model, base_url, resolved api key) — common case is one model
    # for all four stages, which should hit the network once.
    dedup: dict[tuple[str, str, str], list[str]] = {}
    for stage in stages:
        m = cfg.model_for(stage)
        key = (m.model, m.base_url, config_mod.resolve_api_key(m) or "")
        dedup.setdefault(key, []).append(stage)

    results: dict = {}
    if not dedup:
        return results
    with ThreadPoolExecutor(max_workers=min(4, len(dedup))) as pool:
        future_to_stages = {
            pool.submit(ping_stage, cfg, members[0]): members
            for members in dedup.values()
        }
        for future, members in future_to_stages.items():
            try:
                res = future.result(timeout=12.0)
            except Exception as exc:  # noqa: BLE001
                err_label = type(exc).__name__
                for stage in members:
                    m = cfg.model_for(stage)
                    results[stage] = PingResult(
                        stage=stage, model=m.model, ok=False,
                        latency_ms=None, error=err_label,
                    )
                continue
            for stage in members:
                # Reuse the same PingResult across stages that share a config,
                # but tag each with its own stage name so callers can map back.
                results[stage] = replace(res, stage=stage)
    return results


def _format_ping(res) -> str:
    """Render a PingResult as a short Rich-styled cell."""
    if res is None:
        return "[dim]?[/dim]"
    if res.mocked:
        return "[dim]✓ mocked[/dim]"
    if res.ok:
        latency = f"{res.latency_ms} ms" if res.latency_ms is not None else "ok"
        return f"[green]✓[/green] {latency}"
    err = res.error or "failed"
    return f"[red]✗[/red] {err}"


@app.command()
def mcp() -> None:
    """Run the MCP server (stdio). For LLM client config."""
    _init()
    from .mcp import server as mcp_server

    mcp_server.run_stdio()


install_app = typer.Typer(help="Register the MCP server with common LLM clients.")
app.add_typer(install_app, name="install")

uninstall_app = typer.Typer(help="Remove OpenChronicle's MCP entry from LLM clients.")
app.add_typer(uninstall_app, name="uninstall")


@install_app.command("claude-code")
def install_claude_code(
    name: str = typer.Option("openchronicle", help="MCP server name shown to the client."),
    scope: str = typer.Option("user", help="Claude Code scope: user | local | project."),
) -> None:
    """Add (or refresh) OpenChronicle's entry in Claude Code's MCP config.

    Always installs the current URL/transport — if an entry named ``name`` already
    exists at the given scope, it is removed and re-registered.
    """
    cfg = _init()
    from .mcp import server as mcp_server

    if cfg.mcp.transport not in ("sse", "streamable-http"):
        console.print(
            f"[red]MCP transport is {cfg.mcp.transport!r}; install requires sse or streamable-http.[/red]"
        )
        raise typer.Exit(1)
    if not cfg.mcp.auto_start:
        console.print(
            "[yellow]Warning: mcp.auto_start is false — the daemon won't host the server.[/yellow]"
        )

    claude_bin = shutil.which("claude")
    if not claude_bin:
        console.print(
            "[red]`claude` CLI not found on PATH.[/red] "
            "Install Claude Code first, or edit ~/.claude.json manually."
        )
        raise typer.Exit(1)

    url = mcp_server.endpoint_url(cfg)
    transport_flag = "sse" if cfg.mcp.transport == "sse" else "http"

    remove = subprocess.run(
        [claude_bin, "mcp", "remove", "-s", scope, name],
        capture_output=True, text=True, check=False,
    )
    replaced = remove.returncode == 0

    cmd = [
        claude_bin, "mcp", "add",
        "-s", scope,
        "--transport", transport_flag,
        name, url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        console.print(f"[red]claude mcp add failed:[/red]\n{result.stderr or result.stdout}")
        raise typer.Exit(result.returncode)

    verb = "Updated" if replaced else "Registered"
    console.print(f"[green]{verb} {name!r} in Claude Code ({scope} scope).[/green]")
    console.print(f"  URL: {url}")
    console.print(
        "  Make sure the daemon is running (`openchronicle start`) so the server is reachable."
    )


def _claude_desktop_config_path() -> Path:
    return (
        Path.home()
        / "Library"
        / "Application Support"
        / "Claude"
        / "claude_desktop_config.json"
    )


def _load_claude_desktop_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        console.print(
            f"[red]Could not parse {path}:[/red] {exc}\n"
            "Fix the JSON or move the file aside and rerun."
        )
        raise typer.Exit(1) from exc
    if not isinstance(data, dict):
        console.print(f"[red]Unexpected top-level shape in {path} (expected object).[/red]")
        raise typer.Exit(1)
    return data


def _restart_reminder(action: str) -> None:
    console.print(
        f"[yellow]Claude Desktop must be fully quit (Cmd+Q) and reopened to {action}.[/yellow]"
    )
    console.print(
        "[dim]The app only reads claude_desktop_config.json at launch. You won't need to "
        "re-login — restart is enough, your session persists.[/dim]"
    )


@install_app.command("claude-desktop")
def install_claude_desktop(
    name: str = typer.Option("openchronicle", help="MCP server name shown to the client."),
) -> None:
    """Add (or refresh) OpenChronicle's entry in Claude Desktop's MCP config.

    Claude Desktop's JSON config only accepts stdio servers (remote SSE/HTTP
    must be added via Settings → Integrations UI), so we register
    ``openchronicle mcp`` as a subprocess command.

    Every invocation is idempotent — existing entries with the same name are
    overwritten with the current absolute path.
    """
    openchronicle_bin = shutil.which("openchronicle")
    if not openchronicle_bin:
        console.print(
            "[red]`openchronicle` not found on PATH.[/red]\n"
            "Install it globally first with [cyan]uv tool install .[/cyan] "
            "(from the repo), then rerun this command."
        )
        raise typer.Exit(1)

    cfg_path = _claude_desktop_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    data = _load_claude_desktop_config(cfg_path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        console.print(f"[red]`mcpServers` in {cfg_path} is not an object.[/red]")
        raise typer.Exit(1)

    replaced = name in servers
    servers[name] = {
        "command": openchronicle_bin,
        "args": ["mcp"],
    }

    cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    verb = "Updated" if replaced else "Registered"
    console.print(f"[green]{verb} {name!r} in Claude Desktop config.[/green]")
    console.print(f"  file: {cfg_path}")
    console.print(f"  command: {openchronicle_bin} mcp")
    _restart_reminder("pick up the new entry")


@install_app.command("codex")
def install_codex(
    name: str = typer.Option("openchronicle", help="MCP server name shown to the client."),
) -> None:
    """Add (or refresh) OpenChronicle's entry in Codex CLI's MCP config.

    Codex CLI supports streamable-HTTP MCP servers via ``codex mcp add <name> --url <URL>``,
    so we register the daemon's always-on endpoint. The CLI and the IDE extension
    share this config, so a single install covers both clients.

    Every invocation is idempotent — if an entry named ``name`` already exists,
    it is removed and re-registered with the current URL.
    """
    cfg = _init()
    from .mcp import server as mcp_server

    if cfg.mcp.transport not in ("sse", "streamable-http"):
        console.print(
            f"[red]MCP transport is {cfg.mcp.transport!r}; install requires sse or streamable-http.[/red]"
        )
        raise typer.Exit(1)
    if not cfg.mcp.auto_start:
        console.print(
            "[yellow]Warning: mcp.auto_start is false — the daemon won't host the server.[/yellow]"
        )

    codex_bin = shutil.which("codex")
    if not codex_bin:
        console.print(
            "[red]`codex` CLI not found on PATH.[/red] "
            "Install Codex first (https://github.com/openai/codex), "
            "or edit ~/.codex/config.toml manually."
        )
        raise typer.Exit(1)

    url = mcp_server.endpoint_url(cfg)

    remove = subprocess.run(
        [codex_bin, "mcp", "remove", name],
        capture_output=True, text=True, check=False,
    )
    replaced = remove.returncode == 0

    cmd = [codex_bin, "mcp", "add", name, "--url", url]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        console.print(f"[red]codex mcp add failed:[/red]\n{result.stderr or result.stdout}")
        raise typer.Exit(result.returncode)

    verb = "Updated" if replaced else "Registered"
    console.print(f"[green]{verb} {name!r} in Codex CLI.[/green]")
    console.print(f"  URL: {url}")
    console.print(
        "  Make sure the daemon is running (`openchronicle start`) so the server is reachable."
    )


def _opencode_config_path() -> Path:
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _load_opencode_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        console.print(
            f"[red]Could not parse {path}:[/red] {exc}\n"
            "If your config is JSONC (with comments), edit the `mcp` section manually."
        )
        raise typer.Exit(1) from exc
    if not isinstance(data, dict):
        console.print(f"[red]Unexpected top-level shape in {path} (expected object).[/red]")
        raise typer.Exit(1)
    return data


@install_app.command("opencode")
def install_opencode(
    name: str = typer.Option("openchronicle", help="MCP server name shown to the client."),
) -> None:
    """Add (or refresh) OpenChronicle's entry in opencode's MCP config.

    opencode (https://opencode.ai) reads ``~/.config/opencode/opencode.json``
    and supports remote streamable-HTTP MCP servers natively, so we register
    the daemon's always-on endpoint.

    Every invocation is idempotent — an existing entry named ``name`` is
    overwritten with the current URL; other `mcp` entries are preserved.
    """
    cfg = _init()
    from .mcp import server as mcp_server

    if cfg.mcp.transport not in ("sse", "streamable-http"):
        console.print(
            f"[red]MCP transport is {cfg.mcp.transport!r}; install requires sse or streamable-http.[/red]"
        )
        raise typer.Exit(1)
    if not cfg.mcp.auto_start:
        console.print(
            "[yellow]Warning: mcp.auto_start is false — the daemon won't host the server.[/yellow]"
        )

    cfg_path = _opencode_config_path()
    jsonc_path = cfg_path.with_suffix(".jsonc")
    if jsonc_path.exists():
        url = mcp_server.endpoint_url(cfg)
        console.print(
            f"[red]Found {jsonc_path} — can't safely edit JSONC (comments would be lost).[/red]\n"
            "Add this entry under the `mcp` key manually:\n"
            f'  "{name}": {{"type": "remote", "url": "{url}", "enabled": true}}'
        )
        raise typer.Exit(1)

    existed = cfg_path.exists()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data = _load_opencode_config(cfg_path)
    if not existed:
        data["$schema"] = "https://opencode.ai/config.json"

    servers = data.setdefault("mcp", {})
    if not isinstance(servers, dict):
        console.print(f"[red]`mcp` in {cfg_path} is not an object.[/red]")
        raise typer.Exit(1)

    url = mcp_server.endpoint_url(cfg)
    replaced = name in servers
    servers[name] = {
        "type": "remote",
        "url": url,
        "enabled": True,
    }

    cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    verb = "Updated" if replaced else "Registered"
    console.print(f"[green]{verb} {name!r} in opencode config.[/green]")
    console.print(f"  URL: {url}")
    console.print(
        "  Make sure the daemon is running (`openchronicle start`) so the server is reachable."
    )


@install_app.command("mcp-json")
def install_mcp_json(
    name: str = typer.Option("openchronicle", help="MCP server name written into the config."),
    filename: str = typer.Option("mcp.json", help="Output filename (written to CWD)."),
    http: bool = typer.Option(
        False, "--http",
        help="Emit a URL-based entry using the configured HTTP endpoint instead of stdio.",
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite if the file exists."),
) -> None:
    """Generate a generic MCP config in the current directory.

    Shape matches the ``mcpServers`` object used by most local agent
    frameworks (Cursor, Cline, Continue, Zed, Windsurf, custom tools). Drop
    the emitted file next to your agent's config or merge its contents into
    an existing one.
    """
    cfg = _init()
    out_path = Path.cwd() / filename
    if out_path.exists() and not force:
        console.print(
            f"[red]{out_path} already exists.[/red] Use --force to overwrite."
        )
        raise typer.Exit(1)

    if http:
        from .mcp import server as mcp_server

        if cfg.mcp.transport not in ("sse", "streamable-http"):
            console.print(
                f"[red]--http requires mcp.transport to be sse or streamable-http, "
                f"got {cfg.mcp.transport!r}.[/red]"
            )
            raise typer.Exit(1)
        url = mcp_server.endpoint_url(cfg)
        transport_label = "sse" if cfg.mcp.transport == "sse" else "http"
        entry: dict[str, object] = {"url": url, "transport": transport_label}
        summary = f"{transport_label} → {url}"
    else:
        openchronicle_bin = shutil.which("openchronicle") or "openchronicle"
        entry = {"command": openchronicle_bin, "args": ["mcp"]}
        summary = f"stdio → {openchronicle_bin} mcp"

    payload = {"mcpServers": {name: entry}}
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    console.print(f"[green]Wrote {out_path}[/green]")
    console.print(f"  server: {name} ({summary})")
    console.print(
        "[dim]Point your agent framework at this file, or merge `mcpServers` "
        "into its existing MCP config.[/dim]"
    )


@uninstall_app.command("claude-code")
def uninstall_claude_code(
    name: str = typer.Option("openchronicle", help="MCP server name to remove."),
    scope: str = typer.Option("user", help="Claude Code scope the entry was installed at."),
) -> None:
    """Remove OpenChronicle's entry from Claude Code's MCP config.

    Scope must match whatever ``install claude-code`` used (default ``user``).
    Missing entries are treated as success — the command is idempotent.
    """
    claude_bin = shutil.which("claude")
    if not claude_bin:
        console.print(
            "[red]`claude` CLI not found on PATH.[/red] "
            "Install Claude Code first, or edit ~/.claude.json manually."
        )
        raise typer.Exit(1)

    result = subprocess.run(
        [claude_bin, "mcp", "remove", "-s", scope, name],
        capture_output=True, text=True, check=False,
    )
    if result.returncode == 0:
        console.print(f"[green]Removed {name!r} from Claude Code ({scope} scope).[/green]")
        return

    combined = (result.stderr + result.stdout).lower()
    if "no mcp server" in combined or "not found" in combined:
        console.print(
            f"[yellow]No {name!r} entry at {scope} scope — nothing to remove.[/yellow]"
        )
        return

    console.print(f"[red]claude mcp remove failed:[/red]\n{result.stderr or result.stdout}")
    raise typer.Exit(result.returncode)


@uninstall_app.command("codex")
def uninstall_codex(
    name: str = typer.Option("openchronicle", help="MCP server name to remove."),
) -> None:
    """Remove OpenChronicle's entry from Codex CLI's MCP config.

    Missing entries are treated as success — the command is idempotent.
    """
    codex_bin = shutil.which("codex")
    if not codex_bin:
        console.print(
            "[red]`codex` CLI not found on PATH.[/red] "
            "Install Codex first, or edit ~/.codex/config.toml manually."
        )
        raise typer.Exit(1)

    result = subprocess.run(
        [codex_bin, "mcp", "remove", name],
        capture_output=True, text=True, check=False,
    )
    if result.returncode == 0:
        console.print(f"[green]Removed {name!r} from Codex CLI.[/green]")
        return

    combined = (result.stderr + result.stdout).lower()
    if "no mcp server" in combined or "not found" in combined or "does not exist" in combined:
        console.print(f"[yellow]No {name!r} entry in Codex config — nothing to remove.[/yellow]")
        return

    console.print(f"[red]codex mcp remove failed:[/red]\n{result.stderr or result.stdout}")
    raise typer.Exit(result.returncode)


@uninstall_app.command("opencode")
def uninstall_opencode(
    name: str = typer.Option("openchronicle", help="MCP server name to remove."),
) -> None:
    """Remove OpenChronicle's entry from opencode's MCP config.

    Missing config / missing entry are treated as success — the command is
    idempotent.
    """
    cfg_path = _opencode_config_path()
    if not cfg_path.exists():
        console.print(
            f"[yellow]No opencode config at {cfg_path} — nothing to remove.[/yellow]"
        )
        return

    data = _load_opencode_config(cfg_path)
    servers = data.get("mcp")
    if not isinstance(servers, dict) or name not in servers:
        console.print(
            f"[yellow]No {name!r} entry in opencode config — nothing to remove.[/yellow]"
        )
        return

    del servers[name]
    cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    console.print(f"[green]Removed {name!r} from opencode config.[/green]")


@uninstall_app.command("claude-desktop")
def uninstall_claude_desktop(
    name: str = typer.Option("openchronicle", help="MCP server name to remove."),
) -> None:
    """Remove OpenChronicle's entry from Claude Desktop's MCP config.

    Missing config / missing entry are treated as success — the command is
    idempotent.
    """
    cfg_path = _claude_desktop_config_path()
    if not cfg_path.exists():
        console.print(
            f"[yellow]No Claude Desktop config at {cfg_path} — nothing to remove.[/yellow]"
        )
        return

    data = _load_claude_desktop_config(cfg_path)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        console.print(f"[yellow]No {name!r} entry in Claude Desktop config — nothing to remove.[/yellow]")
        return

    del servers[name]
    cfg_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    console.print(f"[green]Removed {name!r} from Claude Desktop config.[/green]")
    _restart_reminder("finalize the removal")


timeline_app = typer.Typer(help="Timeline (short-window activity blocks) subcommands.")
app.add_typer(timeline_app, name="timeline")


@timeline_app.command("tick")
def timeline_tick_cmd() -> None:
    """Build any closed timeline windows right now (synchronous)."""
    cfg = _init()
    from .timeline import tick as tick_mod

    produced = tick_mod.tick_now(cfg)
    console.print(f"[green]Produced {produced} block(s).[/green]")


@timeline_app.command("list")
def timeline_list(
    limit: int = typer.Option(12, "--limit", "-n", help="How many recent blocks to show."),
) -> None:
    """Show the most recent timeline blocks (oldest → newest)."""
    cfg = _init()
    from . import content_privacy
    from .timeline import store as tls

    with fts.cursor() as conn:
        blocks = tls.query_recent(conn, limit=limit)
    if not blocks:
        console.print("[yellow]No timeline blocks yet.[/yellow]")
        return
    for b in blocks:
        safe = content_privacy.sanitize_payload({"apps_used": b.apps_used, "entries": b.entries}, cfg)
        apps = ", ".join(safe["apps_used"]) or "—"
        console.print(
            f"[bold]{b.start_time.strftime('%Y-%m-%d %H:%M')}"
            f"–{b.end_time.strftime('%H:%M')}[/bold] "
            f"({b.capture_count} captures, apps: {apps})"
        )
        for e in safe["entries"]:
            console.print(f"  - {e}")


writer_app = typer.Typer(help="Writer subcommands.")
app.add_typer(writer_app, name="writer")


@writer_app.command("run")
def writer_run() -> None:
    """Reduce any pending sessions and run the classifier on each result."""
    cfg = _init()
    from .writer import agent

    result = agent.run(cfg)
    from . import content_privacy
    console.print(
        f"[bold]reduced={result.reduced} "
        f"classified={result.classified} "
        f"written={len(result.written_ids)}[/bold]"
    )
    for s in content_privacy.sanitize_payload(result.summaries, cfg):
        console.print(f"  - {s}")


@app.command("capture-once")
def capture_once() -> None:
    """Perform one capture immediately (useful for testing)."""
    cfg = _init()
    from .capture import ax_capture, scheduler

    provider = ax_capture.create_provider(
        depth=cfg.capture.ax_depth, timeout=cfg.capture.ax_timeout_seconds
    )
    path = scheduler.capture_once(cfg.capture, provider)
    if path:
        console.print(f"[green]Wrote {path}[/green]")
    else:
        console.print("[red]Capture skipped or failed (check logs).[/red]")
        raise typer.Exit(1)


@app.command("rebuild-index")
def rebuild_index() -> None:
    """Rebuild SQLite FTS index from Markdown files on disk."""
    _init()
    with fts.cursor() as conn:
        files_count, entry_count = entries_mod.rebuild_index(conn)
        index_md.rebuild(conn)
    console.print(
        f"[green]Rebuilt: {files_count} files, {entry_count} entries.[/green]"
    )


@app.command("rebuild-captures-index")
def rebuild_captures_index() -> None:
    """Refresh verified capture files, retaining unmatched index evidence."""
    from .capture import catalog
    from .session.store import processing_lock

    _init()
    buf = paths.capture_buffer_dir()
    indexed = skipped = 0
    with processing_lock("capture retention"), fts.cursor() as conn:
        catalog.recover(conn)
        from .capture import library
        files = library.sources()
        ids = {p.stem for p in files}
        gaps = sum(row[0] not in ids for row in conn.execute("SELECT id FROM captures"))
        for p in files:
            try:
                catalog.backfill(conn, p)
                indexed += 1
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                skipped += 1
    console.print(f"Captures: {indexed} verified, {skipped} unverified, {gaps} index-only retained.")


@app.command()
def config(
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit an API-key-redacted configuration snapshot for local UI clients.",
    ),
    privacy_json: bool = typer.Option(
        False,
        "--privacy-json",
        help="Explicitly emit privacy denylist values for the local Settings editor.",
    ),
    validate_json: bool = typer.Option(
        False,
        "--validate-json",
        help="Validate TOML supplied as a JSON request on stdin.",
    ),
    write_json: bool = typer.Option(
        False,
        "--write-json",
        help="Validate, back up, and atomically write TOML from JSON stdin.",
    ),
    patch_json: bool = typer.Option(
        False,
        "--patch-json",
        help="Patch common non-secret settings from JSON stdin.",
    ),
) -> None:
    """Print, inspect, validate, or safely update config.toml."""
    modes = sum((json_output, privacy_json, validate_json, write_json, patch_json))
    if modes > 1:
        console.print("[red]Choose only one config operation.[/red]")
        raise typer.Exit(2)

    if modes == 0:
        _init()
        p = paths.config_file()
        console.print(f"[bold]{p}[/bold]")
        console.print(p.read_text())
        return

    from . import config_editor

    # Validation and rejected edits must not bootstrap a new config.
    if json_output or privacy_json:
        paths.ensure_dirs()
        config_mod.write_default_if_missing()
    p = paths.config_file()
    if json_output:
        sys.stdout.write(
            json.dumps(
                config_editor.snapshot_payload(p),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        return
    if privacy_json:
        sys.stdout.write(
            json.dumps(
                config_editor.privacy_snapshot_payload(p),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        return

    try:
        request = json.loads(sys.stdin.read())
        if not isinstance(request, dict):
            raise config_editor.ConfigEditorError("request must be a JSON object")

        if validate_json:
            content = request.get("content")
            if not isinstance(content, str):
                raise config_editor.ConfigEditorError("content must be a string")
            config_editor.validate_text(content)
            result = {
                "ok": True,
                "valid": True,
                "sha256": config_editor.sha256_text(content),
            }
        elif write_json:
            content = request.get("content")
            if not isinstance(content, str):
                raise config_editor.ConfigEditorError("content must be a string")
            expected = request.get("expected_sha256")
            if expected is not None and not isinstance(expected, str):
                raise config_editor.ConfigEditorError("expected_sha256 must be a string")
            result = config_editor.write_text_atomic(
                p,
                content,
                expected_sha256=expected,
            )
        else:
            updates = request.get("updates")
            if not isinstance(updates, dict):
                raise config_editor.ConfigEditorError("updates must be a JSON object")
            expected = request.get("expected_sha256")
            if expected is not None and not isinstance(expected, str):
                raise config_editor.ConfigEditorError("expected_sha256 must be a string")
            result = config_editor.apply_updates(
                p,
                updates,
                expected_sha256=expected,
            )
    except (json.JSONDecodeError, config_editor.ConfigEditorError, OSError) as exc:
        sys.stdout.write(
            json.dumps(
                {"ok": False, "error": str(exc)},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        raise typer.Exit(2) from None

    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")


clean_app = typer.Typer(help="Delete past data. Destructive — use with care.")
app.add_typer(clean_app, name="clean")


def _confirm(prompt: str, yes: bool) -> bool:
    if yes:
        return True
    return typer.confirm(prompt, default=False)


def _warn_if_running() -> None:
    pid = _read_pid()
    if pid:
        console.print(
            f"[yellow]Warning: daemon is running (pid {pid}). "
            "Consider `openchronicle stop` first — new data may arrive mid-clean.[/yellow]"
        )


def _clean_captures() -> int:
    from .capture import catalog, retention
    from .session.store import processing_lock
    from . import privacy_pending
    with processing_lock("capture retention"), fts.cursor() as conn:
        catalog.recover(conn)
        from .capture import library
        if library.active():
            raise ValueError("Protected local archive")
        files = list(paths.capture_buffer_dir().glob("*.json"))
        queue = privacy_pending.stats()
        from .capture.generation import MARK
        if ((paths.root() / MARK).exists() or retention.status().get("blocked")
                or queue.get("unavailable") or queue.get("count")
                or queue.get("recovery_floor") is not None or len(files) > retention.MAX_ITEMS
                or sum(p.stat().st_size for p in files) > retention.MAX_BYTES):
            raise ValueError("Protected capture history requires offline review")
        with privacy_pending.retention_barrier(queue) as unchanged:
            if not unchanged or not retention.valid_queue(queue):
                raise ValueError("Privacy queue changed during cleanup")
            for p in files:
                catalog.retire(conn, p)
        return len(files)


def _clean_timeline() -> int:
    with fts.cursor() as conn:
        n = conn.execute("SELECT COUNT(*) FROM timeline_blocks").fetchone()[0]
        conn.execute("DELETE FROM timeline_blocks")
    return n


def _clean_memory() -> tuple[int, int]:
    """Delete memory Markdown files + reset entries/files tables. Returns (files, entries)."""
    mem = paths.memory_dir()
    files = 0
    if mem.exists():
        for p in mem.rglob("*.md"):
            if p.is_file():
                p.unlink()
                files += 1
    with fts.cursor() as conn:
        entries = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        conn.execute("DELETE FROM entries")
        conn.execute("DELETE FROM files")
    return files, entries


def _clean_writer_state() -> bool:
    p = paths.writer_state()
    if p.exists():
        p.unlink()
        return True
    return False


@clean_app.command("captures")
def clean_captures(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Delete all files in the capture buffer."""
    _init()
    buf = paths.capture_buffer_dir()
    count = sum(1 for p in buf.iterdir() if p.suffix == ".json") if buf.exists() else 0
    console.print(f"About to delete {count} capture file(s) under {buf}")
    _warn_if_running()
    if not _confirm("Proceed?", yes):
        console.print("[yellow]Aborted.[/yellow]")
        raise typer.Exit(1)
    n = _clean_captures()
    console.print(f"[green]Deleted {n} capture file(s).[/green]")


@clean_app.command("timeline")
def clean_timeline(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Delete all timeline blocks (short-window activity summaries)."""
    _init()
    with fts.cursor() as conn:
        count = conn.execute("SELECT COUNT(*) FROM timeline_blocks").fetchone()[0]
    console.print(f"About to delete {count} timeline block(s).")
    if not _confirm("Proceed?", yes):
        console.print("[yellow]Aborted.[/yellow]")
        raise typer.Exit(1)
    n = _clean_timeline()
    console.print(f"[green]Deleted {n} timeline block(s).[/green]")


@clean_app.command("memory")
def clean_memory(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Delete all memory Markdown files and reset the FTS index."""
    _init()
    mem = paths.memory_dir()
    md_count = sum(1 for _ in mem.rglob("*.md")) if mem.exists() else 0
    with fts.cursor() as conn:
        entry_count = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    console.print(
        f"About to delete {md_count} Markdown file(s) under {mem} "
        f"and reset {entry_count} entries / {file_count} files in the index."
    )
    _warn_if_running()
    if not _confirm("Proceed?", yes):
        console.print("[yellow]Aborted.[/yellow]")
        raise typer.Exit(1)
    files, entries = _clean_memory()
    console.print(
        f"[green]Deleted {files} Markdown file(s); cleared {entries} index entries.[/green]"
    )


@clean_app.command("all")
def clean_all(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Delete captures, timeline blocks, memory, and writer state. Config is kept."""
    _init()
    buf = paths.capture_buffer_dir()
    mem = paths.memory_dir()
    capture_count = sum(1 for p in buf.iterdir() if p.suffix == ".json") if buf.exists() else 0
    md_count = sum(1 for _ in mem.rglob("*.md")) if mem.exists() else 0
    with fts.cursor() as conn:
        entry_count = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        tlb_count = conn.execute("SELECT COUNT(*) FROM timeline_blocks").fetchone()[0]

    console.print(
        "[bold red]This will delete:[/bold red]\n"
        f"  - {capture_count} capture file(s)\n"
        f"  - {tlb_count} timeline block(s)\n"
        f"  - {md_count} memory Markdown file(s) and {entry_count} index entries\n"
        f"  - writer state\n"
        "[bold]Config ({}) is kept.[/bold]".format(paths.config_file())
    )
    _warn_if_running()
    if not _confirm("Proceed with full wipe?", yes):
        console.print("[yellow]Aborted.[/yellow]")
        raise typer.Exit(1)

    c = _clean_captures()
    t = _clean_timeline()
    f, e = _clean_memory()
    s = _clean_writer_state()
    console.print(
        f"[green]Done. Removed {c} captures, {t} timeline blocks, "
        f"{f} memory files, {e} index entries, writer_state={s}.[/green]"
    )


if __name__ == "__main__":
    app()
