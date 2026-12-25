"""Authenticated, loopback-only privacy console mounted on the existing backend."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from importlib.resources import files

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import (
    content_privacy,
    paths,
    pipeline_health,
    privacy_admin,
    privacy_audit,
    privacy_pending,
    privacy_reader,
    privacy_scope,
    privacy_scope_search,
)
from .capture_pause import capture_is_paused

COOKIE = "oc_privacy_console"
TITLE = "OpenChronicle 隐私控制台"
_OP_LOCKS = {kind: threading.Lock() for kind in ("worker", "retry", "capture")}
_INSTANCE = secrets.token_hex(16)
_CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"


def origin(cfg) -> str:
    return f"http://127.0.0.1:{cfg.mcp.port}"


def _folder():
    folder = paths.root() / "private/content-privacy"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def _key():
    import fcntl
    target = _folder() / "console-key"
    fd = os.open(target, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("console key unavailable")
        key = os.read(fd, 256)
        if not key:
            key = secrets.token_bytes(32)
            os.write(fd, key)
            os.fsync(fd)
        if len(key) != 32:
            raise PermissionError("console key unavailable")
        return key
    finally:
        os.close(fd)


@contextmanager
def _auth_db():
    target = _folder() / "console-auth.sqlite3"
    fd = os.open(target, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    conn = sqlite3.connect(target, timeout=2)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS grants (nonce TEXT PRIMARY KEY, expires REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (digest TEXT PRIMARY KEY, expires REAL NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, action TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, outcome TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '')")
        if "owner" not in {r[1] for r in conn.execute("PRAGMA table_info(operations)")}:
            conn.execute("ALTER TABLE operations ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        conn.execute("DELETE FROM operations WHERE created<?", (time.time()-7*86400,))
        conn.execute("UPDATE operations SET state='interrupted',outcome=? WHERE state='running' AND owner!=?",
                     ('{"error":"backend_restarted"}', _INSTANCE))
        conn.commit()
        with conn:
            yield conn
    finally:
        conn.close()


def open_url(cfg) -> str:
    value = f"{int(time.time())}.{secrets.token_hex(16)}"
    signature = hmac.new(_key(), value.encode(), hashlib.sha256).hexdigest()
    return origin(cfg) + "/privacy#grant=" + value + "." + signature


def _login(grant: str) -> str | None:
    if not isinstance(grant, str) or not re.fullmatch(r"\d{10,12}\.[0-9a-f]{32}\.[0-9a-f]{64}", grant):
        return None
    timestamp, nonce, signature = grant.split(".")
    if not 0 <= time.time() - int(timestamp) <= 60:
        return None
    expected = hmac.new(_key(), f"{timestamp}.{nonce}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    with _auth_db() as conn:
        conn.execute("DELETE FROM grants WHERE expires<?", (time.time(),))
        conn.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
        if conn.execute("INSERT OR IGNORE INTO grants VALUES (?,?)", (nonce, time.time()+120)).rowcount != 1:
            return None
        session = secrets.token_urlsafe(32)
        conn.execute("INSERT INTO sessions VALUES (?,?)", (hashlib.sha256(session.encode()).hexdigest(), time.time()+8*3600))
    return session


def _session(request: Request) -> str | None:
    value = request.cookies.get(COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None
    with _auth_db() as conn:
        row = conn.execute("SELECT 1 FROM sessions WHERE digest=? AND expires>?", (hashlib.sha256(value.encode()).hexdigest(), time.time())).fetchone()
    return value if row else None


def _csrf(session: str) -> str:
    return hmac.new(_key(), ("csrf:"+session).encode(), hashlib.sha256).hexdigest()


def _local(request: Request, cfg) -> bool:
    try:
        peer = request.client.host if request.client else ""
        if not ipaddress.ip_address(peer).is_loopback:
            return False
        if request.headers.get("host") != f"127.0.0.1:{cfg.mcp.port}":
            return False
        if any(h in request.headers for h in ("forwarded", "x-forwarded-for")):
            return False
        if request.headers.get("origin") not in (None, origin(cfg)):
            return False
        return request.headers.get("sec-fetch-site") not in {"cross-site", "same-site"}
    except ValueError:
        return False


def _response(payload, status: int = 200):
    response = JSONResponse(payload, status_code=status)
    return _headers(response)


def _headers(response):
    response.headers.update({"Cache-Control": "no-store", "Content-Security-Policy": _CSP,
                             "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                             "X-Frame-Options": "DENY", "Pragma": "no-cache",
                             "Cross-Origin-Resource-Policy": "same-origin"})
    return response


async def _read_json(request: Request, *, limit: int = 1024):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise ValueError("invalid_request")
        body.extend(chunk)
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("invalid_request")
    return value


def pipeline_status(cfg):
    # A long-lived console may still hold the configuration from startup.
    if paths.config_file().is_file():
        from .config import load
        cfg = load()
    enabled = content_privacy.enabled(cfg)
    queue = privacy_pending.stats(cfg) if enabled else privacy_pending.saved_stats(cfg)
    queue.setdefault("retention_hours", privacy_pending.retention_seconds(cfg) // 3600)
    result = {"capture_paused": capture_is_paused(), "capture_queue": queue,
              "health": pipeline_health.read(cfg, queue=queue),
              "content_privacy_enabled": enabled, "images_omitted": enabled}
    try:
        scope = privacy_scope.load().metadata()
        result["protection_scope"] = {k: scope[k] for k in ("mode", "unknown_action", "member_count", "unrelated_count")}
    except content_privacy.PrivacyBlocked:
        result["protection_scope"] = {"mode": "unavailable", "unknown_action": "mask"}
    db = paths.index_db()
    if not db.exists():
        return {**result, "summaries_pending": 0, "classifications_pending": 0}
    conn = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True)
    try:
        result["summaries_pending"] = conn.execute("SELECT count(*) FROM sessions WHERE status IN ('ended','failed')").fetchone()[0]
        result["classifications_pending"] = conn.execute("SELECT count(*) FROM sessions WHERE last_error='classification pending'").fetchone()[0]
        result["timeline_latest"] = conn.execute("SELECT max(end_time) FROM timeline_blocks").fetchone()[0]
        result["capture_latest"] = conn.execute("SELECT max(timestamp) FROM captures").fetchone()[0]
        result["memory_latest"] = conn.execute("SELECT max(timestamp) FROM entries").fetchone()[0]
    finally:
        conn.close()
    return result


def register(server, cfg):
    """Register only fixed routes; no arbitrary file, SQL or shell endpoint."""
    def authorized(request, *, write=False):
        if not _local(request, cfg):
            return None, _response({"error": "local_access_only"}, 403)
        try:
            session = _session(request)
        except (OSError, sqlite3.Error):
            return None, _response({"error": "console_unavailable"}, 503)
        if not session:
            return None, _response({"error": "login_required"}, 401)
        provided_csrf = request.headers.get("x-oc-csrf", "")
        if write and (request.headers.get("origin") != origin(cfg)
                      or not re.fullmatch(r"[0-9a-f]{64}", provided_csrf)
                      or not hmac.compare_digest(provided_csrf, _csrf(session))):
            return None, _response({"error": "request_not_authorized"}, 403)
        return session, None

    def reader_key(session):
        return hmac.new(_key(), ("reader:"+session).encode(), hashlib.sha256).digest()

    def reader_error(exc):
        code = exc.code if isinstance(exc, privacy_reader.ReaderUnavailable) else "reader_unavailable"
        status = 409 if code in {"reader_reference_expired", "reader_record_changed"} else 404 if code == "reader_record_missing" else 403 if code == "reader_protection_required" else 400 if code in {"invalid_request", "reader_record_too_large"} else 503
        return _response({"error": code}, status)

    def scope_error(exc):
        codes = {"scope_invalid", "scope_changed", "scope_member_name_required", "scope_self_required",
                 "scope_use_original_values", "scope_no_credentials", "scope_entity_missing", "scope_entity_invalid",
                 "scope_personal_setup_required", "scope_protected_conflict", "scope_member_required"}
        code = str(exc) if isinstance(exc, privacy_scope.ScopeError) and str(exc) in codes else "scope_unavailable"
        return _response({"error": code}, 409 if code == "scope_changed" else 503 if code == "scope_unavailable" else 400)

    def scope_proof(session, alias, revision, timestamp):
        return hmac.new(reader_key(session), f"scope-review:{alias}:{revision}:{timestamp}".encode(), hashlib.sha256).hexdigest()

    @server.custom_route("/privacy/api/scope", methods=["GET"])
    async def scope_status(request: Request):
        _, error = authorized(request)
        if error:
            return error
        try:
            return _response((await run_in_threadpool(privacy_scope.load)).metadata())
        except Exception as exc:
            return scope_error(exc)

    @server.custom_route("/privacy/api/scope/pending", methods=["GET"])
    async def scope_pending(request: Request):
        _, error = authorized(request)
        if error:
            return error
        try:
            data = await run_in_threadpool(privacy_scope.pending, before=int(request.query_params.get("before", "0")))
            return _response(data)
        except (ValueError, TypeError):
            return scope_error(privacy_scope.ScopeError("scope_invalid"))
        except Exception as exc:
            return scope_error(exc)

    async def scope_write(request, operation):
        session, error = authorized(request, write=True)
        if error:
            return error
        if not content_privacy.enabled(cfg):
            return _response({"error": "reader_protection_required"}, 403)
        try:
            body = await _read_json(request, limit=privacy_scope.MAX_BYTES if operation == "save" else 2048)
            if operation == "search" and set(body) == {"query", "label", "view", "offset", "snapshot"}:
                return _response(await run_in_threadpool(privacy_scope_search.search, **body))
            if operation == "edit" and body == {}:
                policy = await run_in_threadpool(privacy_scope.load)
                return _response({"policy": policy.data, "revision": policy.revision})
            if operation == "save" and set(body) == {"policy", "revision"}:
                return _response(await run_in_threadpool(privacy_scope.save, body["policy"], body["revision"]))
            if operation == "reveal" and set(body) == {"alias", "revision"}:
                if not content_privacy.enabled(cfg):
                    return _response({"error": "reader_protection_required"}, 403)
                value = await run_in_threadpool(privacy_scope.reveal, body["alias"], body["revision"])
                timestamp = int(time.time())
                proof = f"{timestamp}." + scope_proof(session, body["alias"], body["revision"], timestamp)
                return _response({**value, "proof": proof, "visible_seconds": 30})
            if operation == "confirm" and set(body) == {"alias", "revision", "proof", "action", "member_id"}:
                proof = body["proof"]
                if not isinstance(proof, str) or not re.fullmatch(r"\d{10}\.[0-9a-f]{64}", proof):
                    return _response({"error": "request_not_authorized"}, 403)
                stamp, signature = proof.split(".")
                if not 0 <= time.time()-int(stamp) <= 90 or not hmac.compare_digest(signature, scope_proof(session, body["alias"], body["revision"], stamp)):
                    return _response({"error": "request_not_authorized"}, 403)
                return _response(await run_in_threadpool(privacy_scope.confirm, body["alias"], body["revision"], body["action"], body["member_id"]))
            return scope_error(privacy_scope.ScopeError("scope_invalid"))
        except (ValueError, TypeError, AttributeError):
            return scope_error(privacy_scope.ScopeError("scope_invalid"))
        except Exception as exc:
            return scope_error(exc)

    @server.custom_route("/privacy/api/scope/edit", methods=["POST"])
    async def scope_edit(request: Request):
        return await scope_write(request, "edit")

    @server.custom_route("/privacy/api/scope/search", methods=["POST"])
    async def scope_search(request: Request):
        return await scope_write(request, "search")

    @server.custom_route("/privacy/api/scope/save", methods=["POST"])
    async def scope_save(request: Request):
        return await scope_write(request, "save")

    @server.custom_route("/privacy/api/scope/reveal", methods=["POST"])
    async def scope_reveal(request: Request):
        return await scope_write(request, "reveal")

    @server.custom_route("/privacy/api/scope/confirm", methods=["POST"])
    async def scope_confirm(request: Request):
        return await scope_write(request, "confirm")

    @server.custom_route("/privacy/api/reader", methods=["GET"])
    async def reader_catalog(request: Request):
        session, error = authorized(request)
        if error:
            return error
        try:
            if not content_privacy.enabled(cfg):
                raise privacy_reader.ReaderUnavailable("reader_protection_required")
            data = await run_in_threadpool(privacy_reader.catalog, request.query_params.get("kind", "summary"),
                                          key=reader_key(session), offset=int(request.query_params.get("offset", "0")))
            return _response(data)
        except ValueError:
            return _response({"error": "invalid_request"}, 400)
        except (privacy_reader.ReaderUnavailable, content_privacy.PrivacyBlocked, OSError, sqlite3.Error) as exc:
            return reader_error(exc)

    async def reader_body(request, *, reveal):
        session, error = authorized(request, write=True)
        if error:
            return error
        try:
            body = await _read_json(request)
            field = "token" if reveal else "ref"
            if set(body) != {field}:
                return _response({"error": "invalid_request"}, 400)
            operation = privacy_reader.reveal_record if reveal else privacy_reader.open_record
            data = await run_in_threadpool(operation, body[field], cfg, key=reader_key(session))
            return _response(data)
        except (ValueError, TypeError):
            return _response({"error": "invalid_request"}, 400)
        except (privacy_reader.ReaderUnavailable, content_privacy.PrivacyBlocked, OSError, sqlite3.Error) as exc:
            return reader_error(exc)

    @server.custom_route("/privacy/api/reader/open", methods=["POST"])
    async def reader_open(request: Request):
        return await reader_body(request, reveal=False)

    @server.custom_route("/privacy/api/reader/reveal", methods=["POST"])
    async def reader_reveal(request: Request):
        return await reader_body(request, reveal=True)

    @server.custom_route("/privacy", methods=["GET"])
    async def page(request: Request):
        if not _local(request, cfg):
            return _response({"error": "local_access_only"}, 403)
        body = files("openchronicle").joinpath("_console/index.html").read_text()
        return _headers(Response(body, media_type="text/html"))

    @server.custom_route("/privacy/app.js", methods=["GET"])
    async def javascript(request: Request):
        if not _local(request, cfg):
            return _response({"error": "local_access_only"}, 403)
        return _headers(Response(files("openchronicle").joinpath("_console/app.js").read_text(), media_type="text/javascript"))

    @server.custom_route("/privacy/style.css", methods=["GET"])
    async def stylesheet(request: Request):
        if not _local(request, cfg):
            return _response({"error": "local_access_only"}, 403)
        return _headers(Response(files("openchronicle").joinpath("_console/style.css").read_text(), media_type="text/css"))

    @server.custom_route("/privacy/reader.js", methods=["GET"])
    async def reader_javascript(request: Request):
        if not _local(request, cfg):
            return _response({"error": "local_access_only"}, 403)
        return _headers(Response(files("openchronicle").joinpath("_console/reader.js").read_text(), media_type="text/javascript"))

    @server.custom_route("/privacy/scope.js", methods=["GET"])
    async def scope_javascript(request: Request):
        if not _local(request, cfg):
            return _response({"error": "local_access_only"}, 403)
        return _headers(Response(files("openchronicle").joinpath("_console/scope.js").read_text(), media_type="text/javascript"))

    @server.custom_route("/privacy/api/login", methods=["POST"])
    async def login(request: Request):
        if not _local(request, cfg) or request.headers.get("origin") != origin(cfg):
            return _response({"error": "local_access_only"}, 403)
        try:
            body = await _read_json(request)
            session = _login(body.get("grant"))
            if session is None:
                return _response({"error": "grant_expired"}, 401)
            response = _response({"ok": True, "csrf": _csrf(session)})
            response.set_cookie(COOKIE, session, max_age=8*3600, httponly=True, samesite="strict", path="/privacy")
            return response
        except (ValueError, TypeError, AttributeError):
            return _response({"error": "invalid_request"}, 400)

    @server.custom_route("/privacy/api/summary", methods=["GET"])
    async def summary(request: Request):
        session, error = authorized(request)
        if error:
            return error
        try:
            hours = int(request.query_params.get("hours", "24"))
            stats = await run_in_threadpool(privacy_audit.summary, hours=hours)
            pipeline = await run_in_threadpool(pipeline_status, cfg)
            return _response({"ok": True, "csrf": _csrf(session), "statistics": stats, "pipeline": pipeline,
                              "local_only": True, "stores_content": False, "time": time.time()})
        except (ValueError, OSError, sqlite3.Error):
            return _response({"error": "statistics_unavailable"}, 503)

    @server.custom_route("/privacy/api/requests", methods=["GET"])
    async def requests(request: Request):
        _, error = authorized(request)
        if error:
            return error
        try:
            query = request.query_params
            data = await run_in_threadpool(privacy_audit.history, hours=int(query.get("hours", "24")),
                source=query.get("source", "all"), result=query.get("result", "all"),
                limit=int(query.get("limit", "50")), offset=int(query.get("offset", "0")))
            return _response(data)
        except ValueError:
            return _response({"error": "invalid_request"}, 400)

    @server.custom_route("/privacy/api/service", methods=["GET"])
    async def service(request: Request):
        _, error = authorized(request)
        if error:
            return error
        try:
            return _response(await run_in_threadpool(privacy_admin.request, cfg, "status"))
        except privacy_admin.AdminUnavailable as exc:
            return _response({"ok": False, "error": str(exc)}, 503)

    @server.custom_route("/privacy/api/actions", methods=["POST"])
    async def action(request: Request):
        _, error = authorized(request, write=True)
        if error:
            return error
        if not request.headers.get("content-type", "").startswith("application/json"):
            return _response({"error": "invalid_request"}, 400)
        claimed = False
        thread_started = False
        operation_lock = None
        try:
            body = await _read_json(request)
            name, identifier = body.get("action"), body.get("id", "")
            if set(body) != {"action", "id"} or name not in {"worker_start", "worker_stop", "worker_restart", "retry_once", "capture_pause", "capture_resume"} or not re.fullmatch(r"[0-9a-f]{32}", identifier):
                return _response({"error": "invalid_request"}, 400)
            operation_lock = _OP_LOCKS["worker" if name.startswith("worker_") else "capture" if name.startswith("capture_") else "retry"]
            with _auth_db() as conn:
                previous = conn.execute("SELECT action FROM operations WHERE id=?", (identifier,)).fetchone()
                if previous:
                    if previous[0] != name:
                        return _response({"error": "operation_conflict"}, 409)
                    return _response({"ok": True, "id": identifier}, 202)
                if not operation_lock.acquire(blocking=False):
                    return _response({"error": "operation_in_progress"}, 409)
                claimed = True
                conn.execute("INSERT INTO operations VALUES (?,?,?,?,?,?)", (identifier, name, time.time(), "running", "{}", _INSTANCE))
            def run():
                state, outcome = "failed", {"error": "operation_failed"}
                try:
                    if name.startswith("worker_"):
                        privacy_admin.request(cfg, "control", action=name.removeprefix("worker_"))
                    elif name == "retry_once":
                        from .capture.scheduler import _write_capture
                        from .session.tick import retry_once
                        written = privacy_pending.drain(cfg, _write_capture, limit=1)
                        attempted = retry_once(cfg)
                        outcome = {"ok": True, "captures_written": len(written), "sessions_attempted": attempted}
                    else:
                        from .capture_pause import clear_capture_pause, write_capture_pause
                        if name == "capture_pause":
                            write_capture_pause(datetime.now().isoformat().encode())
                        else:
                            clear_capture_pause()
                    state = "complete"
                    if name != "retry_once":
                        outcome = {"ok": True}
                except Exception:
                    state, outcome = "failed", {"error": "operation_failed"}
                finally:
                    try:
                        with _auth_db() as conn:
                            conn.execute("UPDATE operations SET state=?,outcome=? WHERE id=?", (state, json.dumps(outcome), identifier))
                    finally:
                        operation_lock.release()
            threading.Thread(target=run, daemon=True, name="privacy-console-action").start()
            thread_started = True
            return _response({"ok": True, "id": identifier}, 202)
        except (ValueError, TypeError, AttributeError):
            if claimed and not thread_started:
                operation_lock.release()
            return _response({"error": "invalid_request"}, 400)
        except (OSError, sqlite3.Error, RuntimeError):
            if claimed and not thread_started:
                operation_lock.release()
            return _response({"error": "console_unavailable"}, 503)

    @server.custom_route("/privacy/api/operations", methods=["GET"])
    async def operations(request: Request):
        _, error = authorized(request)
        if error:
            return error
        with _auth_db() as conn:
            rows = conn.execute("SELECT id,action,created,state,outcome FROM operations ORDER BY created DESC LIMIT 20").fetchall()
        return _response({"items": [{"id": r[0], "action": r[1], "created": r[2], "state": r[3], "outcome": json.loads(r[4])} for r in rows]})
