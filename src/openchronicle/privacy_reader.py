"""Read selected derived records locally; never send reader content to a model.

The browser gets session-bound record handles, not an arbitrary-text decrypt
API. Reveal handles bind to the exact masked record version that was opened.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime

from . import content_privacy, paths, privacy_audit

KINDS = {"timeline": "时间线", "summary": "会话摘要", "memory": "长期记忆"}
MAX_BODY = 60_000
PAGE_SIZE = 20
REVEAL_SECONDS = 30
_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


class ReaderUnavailable(RuntimeError):
    def __init__(self, code="reader_unavailable"):
        self.code = code
        super().__init__(code)


def _time(value):
    try:
        return datetime.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        return None


@contextmanager
def _database():
    db = paths.index_db()
    if not db.is_file():
        raise ReaderUnavailable("reader_empty")
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def _table(conn, kind):
    table = "timeline_blocks" if kind == "timeline" else "entries"
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone() is not None


def _selection(kind):
    # All identifiers and clauses are fixed in code, never browser-controlled SQL.
    if kind == "timeline":
        return "timeline_blocks", "start_time", "entries", "1=1"
    clause = "prefix='event'" if kind == "summary" else "prefix!='event'"
    return "entries", "timestamp", "content", clause + " AND (superseded IS NULL OR superseded=0 OR superseded='0' OR superseded='')"


def _sign(payload, key):
    value = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(key, value.encode(), hashlib.sha256).hexdigest()
    return value + "." + signature


def _verify(token, key, purpose):
    if not isinstance(token, str) or len(token) > 1000 or not re.fullmatch(r"[A-Za-z0-9_-]+\.[0-9a-f]{64}", token):
        raise ReaderUnavailable("reader_reference_expired")
    value, signature = token.split(".")
    if not hmac.compare_digest(hmac.new(key, value.encode(), hashlib.sha256).hexdigest(), signature):
        raise ReaderUnavailable("reader_reference_expired")
    try:
        data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        fields = {"purpose", "kind", "id", "expires"} | ({"digest"} if purpose == "reveal" else set())
        if (not isinstance(data, dict) or set(data) != fields or data["purpose"] != purpose
                or data["kind"] not in KINDS or not isinstance(data["id"], str) or not _ID.fullmatch(data["id"])
                or type(data["expires"]) not in (int, float) or not time.time() <= data["expires"] <= time.time() + 1801):
            raise ValueError()
        if purpose == "reveal" and (not isinstance(data["digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["digest"])):
            raise ValueError()
        return data
    except (ValueError, TypeError, KeyError):
        raise ReaderUnavailable("reader_reference_expired") from None


def catalog(kind, *, key, offset=0):
    if kind not in KINDS or type(offset) is not int or not 0 <= offset <= 100_000:
        raise ReaderUnavailable("invalid_request")
    try:
        with _database() as conn:
            if not _table(conn, kind):
                return {"items": [], "has_more": False, "offset": offset}
            table, stamp, body, clause = _selection(kind)
            rows = conn.execute(f"SELECT id,{stamp} AS stamp,length({body}) AS chars FROM {table} WHERE {clause} ORDER BY {stamp} DESC,id DESC LIMIT ? OFFSET ?", (PAGE_SIZE+1, offset)).fetchall()
        items = []
        for row in rows[:PAGE_SIZE]:
            if not isinstance(row["id"], str) or not _ID.fullmatch(row["id"]):
                continue
            items.append({"ref": _sign({"purpose": "open", "kind": kind, "id": row["id"], "expires": time.time()+1800}, key),
                          "kind": kind, "time": _time(row["stamp"]), "chars": row["chars"], "readable": 0 < (row["chars"] or 0) <= MAX_BODY})
        return {"items": items, "has_more": len(rows) > PAGE_SIZE, "offset": offset}
    except ReaderUnavailable as exc:
        if exc.code == "reader_empty":
            return {"items": [], "has_more": False, "offset": offset}
        raise
    except (OSError, sqlite3.Error):
        raise ReaderUnavailable() from None


def _load(data):
    kind = data["kind"]
    with _database() as conn:
        if not _table(conn, kind):
            raise ReaderUnavailable("reader_record_missing")
        table, stamp, body, clause = _selection(kind)
        rows = conn.execute(f"SELECT {stamp} AS stamp,substr({body},1,?) AS body FROM {table} WHERE id=? AND {clause} LIMIT 2", (MAX_BODY+1, data["id"])).fetchall()
    if len(rows) != 1:
        raise ReaderUnavailable("reader_record_missing")
    raw = rows[0]["body"]
    if not isinstance(raw, str) or len(raw) > MAX_BODY:
        raise ReaderUnavailable("reader_record_too_large")
    if kind == "timeline":
        try:
            lines = json.loads(raw)
            if not isinstance(lines, list) or any(not isinstance(x, str) for x in lines):
                raise ValueError()
            raw = "\n\n".join(lines)
        except (ValueError, TypeError):
            raise ReaderUnavailable() from None
    return raw, _time(rows[0]["stamp"])


def _masked(data, cfg):
    if not content_privacy.enabled(cfg):
        raise ReaderUnavailable("reader_protection_required")
    raw, stamp = _load(data)
    # Use only local rules and already-known identities. This view does not run
    # historical material through ITX or a cloud LLM, even on cache misses.
    with privacy_audit.scope("reader", "local_view"):
        masked = content_privacy.sanitize_payload(raw, cfg, _local_only=True)
    if len(masked) > content_privacy.MAX_CHARS:
        raise ReaderUnavailable("reader_record_too_large")
    return masked, stamp


def open_record(ref, cfg, *, key):
    data = _verify(ref, key, "open")
    body, stamp = _masked(data, cfg)
    token = {"purpose": "reveal", "kind": data["kind"], "id": data["id"],
             "digest": hashlib.sha256(body.encode()).hexdigest(), "expires": time.time()+600}
    return {"kind": data["kind"], "time": stamp, "body": body,
            "alias_count": len(content_privacy.ALIAS_RE.findall(body)), "reveal_token": _sign(token, key)}


def reveal_record(token, cfg, *, key):
    data = _verify(token, key, "reveal")
    body, _ = _masked(data, cfg)
    if not hmac.compare_digest(hashlib.sha256(body.encode()).hexdigest(), data["digest"]):
        raise ReaderUnavailable("reader_record_changed")
    text, restored, missing = content_privacy.restore_for_local_display(body)
    return {"body": text, "restored": restored, "unresolved": missing, "visible_seconds": REVEAL_SECONDS}
