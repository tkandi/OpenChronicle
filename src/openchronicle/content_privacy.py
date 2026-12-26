"""Local content privacy boundary shared by capture, model calls and MCP.

The detector returns spans only. Replacement and alias resolution stay local.
No detector errors, source text, or model responses are written to logs here.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import math
import os
import re
import socket
import sqlite3
import stat
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import paths, privacy_audit, privacy_boundaries

POLICY_VERSION = "content-privacy-v1"
MODEL_REVISION = "7ffa9a043d54d1be65afb281eddf0ffbe629385b"
WIRE_PROTOCOL = "opf-spans-v1"
LABELS = frozenset({"account_number", "private_address", "private_email", "private_person",
                    "private_phone", "private_url", "private_date", "secret"})
IMAGE_KEYS = frozenset({"screenshot", "screenshots", "image_base64", "screenshot_b64",
                        "screenshot_mime", "image_url", "input_image"})
MAX_CHARS = 100_000
MAX_WIRE_BYTES = 2_000_000
ALIAS_RE = re.compile(r"\[(?:ACCOUNT_NUMBER|PRIVATE_ADDRESS|PRIVATE_EMAIL|PRIVATE_PERSON|PRIVATE_PHONE|PRIVATE_URL|PRIVATE_DATE)_[0-9a-f]{20}\]")
PLACEHOLDER_RE = re.compile(ALIAS_RE.pattern + r"|\[SECRET\]")
_VAULT_LOCK = threading.RLock()
_REMOTE_DETECT_LOCK = threading.Lock()
_SYSTEM_TIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][0-9:.+Z-]+)?|\d{2}:\d{2}(?::\d{2})?")
_TIME_KEYS = {"timestamp", "created", "updated", "time", "start_time", "end_time"}
_SECRET_NAME = r"(?:(?:[A-Za-z][A-Za-z0-9]{0,63}[_ .-]){0,4}(?:password|passwd|pwd|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|secret|token|authorization|session[_ -]?(?:id|token)|private[_ -]?key|recovery[_ -]?code|cvv|pin|cookie)|密码|密钥|令牌|恢复码|验证码)"
_SECRET_KEY = re.compile(r"(?i)" + _SECRET_NAME)
_NUMBER_KEY = re.compile(r"(?i)(?:.*(?:phone|mobile|account|bank|card|password|secret|token).*|身份证|银行卡|手机号)")
_STRUCTURAL_KEYS = frozenset(["timestamp", "schema_version", "trigger", "event_type", "app", "app_name", "bundle_id", "title", "window_title", "window_meta", "focused_element", "role", "subrole", "identifier", "value", "is_editable", "value_length", "visible_text", "url", "ax_unavailable", "ax_skipped", "content_privacy", "policy", "images_omitted", "path", "description", "tags", "status", "entry_count", "created", "updated", "entries", "count", "query", "results", "content", "rank", "superseded_by", "body", "file", "file_stem", "source", "availability", "screenshot_available", "focused_role", "focused_value", "focused_value_preview", "screenshot_stripped", "start_time", "end_time", "time", "timezone", "summary", "sub_tasks", "apps_used", "capture_count", "top_k", "limit", "since", "until", "tail_n", "include_superseded", "paths", "prefix_filter", "id", "old_entry_id", "new_id", "new_content", "reason", "name", "ok", "error", "retryable", "recent_captures_headline", "recent_captures_fulltext", "recent_timeline_blocks", "schema"])


class InspectedCapture(dict):
    """In-process receipt; a JSON field cannot forge this persistence receipt."""


class PrivacyBlocked(RuntimeError):
    """A retryable privacy failure. The message is always content-free."""

    def __init__(self, code: str = "inspection_failed") -> None:
        allowed = {"inspection_failed", "detector_unavailable", "invalid_response",
                   "payload_too_large", "unsupported_payload", "image_not_inspected",
                   "vault_unavailable", "invalid_configuration"}
        allowed.update({"detector_busy", "inspection_timeout", "scope_unavailable", "scope_changed"})
        self.code = code if code in allowed else "inspection_failed"
        super().__init__(f"content privacy blocked: {self.code}")


def socket_path() -> Path:
    return paths.runtime_dir() / "content-privacy.sock"


def enabled(cfg: Any = None) -> bool:
    if cfg is None:
        from .config import load
        cfg = load()
    capture = getattr(cfg, "capture", cfg)
    value = getattr(capture, "content_privacy_enabled", False)
    if type(value) is not bool:
        raise PrivacyBlocked("invalid_configuration")
    return value


def _timeout(cfg: Any = None) -> float:
    if cfg is None:
        from .config import load
        cfg = load()
    value = getattr(getattr(cfg, "capture", cfg), "content_privacy_timeout_seconds", 30.0)
    if type(value) not in (int, float) or not math.isfinite(value) or not 1 <= value <= 300:
        raise PrivacyBlocked("invalid_configuration")
    return float(value)


def remote_token_path() -> Path:
    return paths.root() / "private" / "content-privacy" / "remote-token"


def _remote_rpc(endpoint: str, payload: dict, timeout: float) -> dict:
    """Authenticated tailnet HTTPS, without proxy inheritance or redirects."""
    from urllib.parse import urlsplit

    import httpx
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or not url.hostname.endswith(".ts.net")
            or url.username or url.password or url.query or url.fragment
            or url.path != "/v1/inspect" or url.port not in (None, 443, 8443)):
        raise PrivacyBlocked("invalid_configuration")
    key_file = remote_token_path()
    info = key_file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PrivacyBlocked("invalid_configuration")
    token = key_file.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise PrivacyBlocked("invalid_configuration")
    raw = json.dumps(payload, ensure_ascii=False).encode()
    if len(raw) > MAX_WIRE_BYTES:
        raise PrivacyBlocked("payload_too_large")
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client:
        if payload.get("op") == "detect":
            return _serialized_remote_detection(
                lambda remaining: _remote_reply(client, endpoint, raw, token, remaining),
                timeout,
            )
        return _remote_reply(client, endpoint, raw, token, timeout)


def _serialized_remote_detection(
    request: Callable[[float], dict], timeout: float,
) -> dict:
    """Queue concurrent local callers before the ITX worker's single GPU slot."""
    import httpx

    deadline = time.monotonic() + timeout
    delays = iter((0.25, 0.75, 1.5))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not _REMOTE_DETECT_LOCK.acquire(timeout=remaining):
            raise PrivacyBlocked("inspection_timeout")
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PrivacyBlocked("inspection_timeout")
            return request(remaining)
        except httpx.TimeoutException:
            raise PrivacyBlocked("inspection_timeout") from None
        except PrivacyBlocked as exc:
            delay = next(delays, None)
            if (exc.code not in {"detector_busy", "inspection_timeout"}
                    or delay is None or time.monotonic() + delay >= deadline):
                raise
        finally:
            _REMOTE_DETECT_LOCK.release()
        # A cold long request can reuse the server's inspected chunks on retry.
        # Release the slot during backoff so other local calls can proceed.
        time.sleep(delay)


def _remote_reply(client, endpoint: str, raw: bytes, token: str, timeout: float) -> dict:
    with client.stream("POST", endpoint, content=raw, timeout=timeout,
                       headers={"Authorization": "Bearer " + token,
                                "Content-Type": "application/json"}) as response:
        if response.status_code != 200:
            raise PrivacyBlocked("detector_unavailable")
        reply = bytearray()
        for chunk in response.iter_bytes():
            reply.extend(chunk)
            if len(reply) > MAX_WIRE_BYTES:
                raise PrivacyBlocked("invalid_response")
    result = json.loads(reply)
    if (not isinstance(result, dict)
            or result.get("model") != "openai/privacy-filter"
            or result.get("revision") != MODEL_REVISION
            or result.get("protocol") != WIRE_PROTOCOL
            or result.get("offset_unit") != "unicode_codepoint"):
        raise PrivacyBlocked("invalid_response")
    if result.get("ok") is not True:
        if result.get("ok") is False and result.get("error") in {"detector_busy", "inspection_timeout", "inspection_failed"}:
            raise PrivacyBlocked(result["error"])
        raise PrivacyBlocked("invalid_response")
    return result


def _rpc(payload: dict, timeout: float, cfg: Any = None) -> dict:
    try:
        if cfg is None:
            from .config import load
            cfg = load()
        endpoint = getattr(getattr(cfg, "capture", cfg), "content_privacy_endpoint", "")
        if not isinstance(endpoint, str):
            raise PrivacyBlocked("invalid_configuration")
        if endpoint:
            return _remote_rpc(endpoint, payload, timeout)
        target = socket_path()
        info = target.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PrivacyBlocked("detector_unavailable")
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
        if len(raw) > MAX_WIRE_BYTES:
            raise PrivacyBlocked("payload_too_large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(target))
            if hasattr(client, "getpeereid") and client.getpeereid()[0] != os.getuid():
                raise PrivacyBlocked("detector_unavailable")
            client.sendall(raw)
            with client.makefile("rb") as stream:
                reply = stream.readline(MAX_WIRE_BYTES + 1)
        if len(reply) > MAX_WIRE_BYTES or not reply.endswith(b"\n"):
            raise PrivacyBlocked("invalid_response")
        result = json.loads(reply)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise PrivacyBlocked("detector_unavailable")
        return result
    except PrivacyBlocked:
        raise
    except Exception:
        raise PrivacyBlocked("detector_unavailable") from None


def status(cfg: Any = None) -> dict:
    from . import pipeline_health, privacy_pending

    if not enabled(cfg):
        result = {"enabled": False, "state": "disabled"}
        saved = privacy_pending.saved_stats(cfg)
        if saved:
            result["pending"] = saved
        return result
    try:
        pending = privacy_pending.stats(cfg)
    except Exception:
        return {"enabled": True, "state": "blocked", "reason": "vault_unavailable"}
    try:
        result = _rpc({"op": "health"}, min(2.0, _timeout(cfg)), cfg)
        info = {"enabled": True, "state": "ready", "policy": POLICY_VERSION,
                **{k: result[k] for k in ("model", "revision", "device") if k in result}}
        info["pending"] = pending
        if isinstance(result.get("metrics"), dict):
            info["detector_metrics"] = {
                k: v for k, v in result["metrics"].items()
                if k in {"requests", "cache_hits", "busy", "timeouts", "failures"} and type(v) is int
            }
        failure = pipeline_health.recent_inspection_failure()
        if failure:
            info.update(state="blocked", reason=failure)
        return info
    except PrivacyBlocked as exc:
        return {"enabled": True, "state": "blocked", "reason": exc.code,
                "pending": pending}


def _record_state(state: str, count: int = 0) -> None:
    """Bounded, content-free diagnostics; never a prerequisite for blocking."""
    try:
        paths.runtime_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
        dest = paths.runtime_dir() / "content-privacy-status.json"
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"state": state, "time": time.time(), "redactions": count,
                       "policy": POLICY_VERSION}, stream)
        os.replace(tmp, dest)
    except OSError:
        pass


def _vault():
    from cryptography.fernet import Fernet
    folder = paths.root() / "private" / "content-privacy"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    key_path = folder / "key"
    try:
        fd = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(Fernet.generate_key())
    info = key_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PrivacyBlocked("vault_unavailable")
    key = key_path.read_bytes()
    db_path = folder / "aliases.sqlite3"
    # Create with private permissions before SQLite opens it.
    fd = os.open(db_path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    os.chmod(db_path, 0o600)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.execute("CREATE TABLE IF NOT EXISTS aliases (alias TEXT PRIMARY KEY, value BLOB NOT NULL)")
    return conn, Fernet(key), base64.urlsafe_b64decode(key)


def _alias(label: str, value: str) -> str:
    if label == "secret":
        return "[SECRET]"
    try:
        with _VAULT_LOCK:
            conn, cipher, key = _vault()
            try:
                digest = hmac.new(key, (label + "\0" + value).encode(), hashlib.sha256).hexdigest()[:20]
                alias = f"[{label.upper()}_{digest}]"
                with conn:
                    conn.execute("INSERT OR IGNORE INTO aliases VALUES (?, ?)",
                                 (alias, cipher.encrypt(value.encode())))
                return alias
            finally:
                conn.close()
    except PrivacyBlocked:
        raise
    except Exception:
        raise PrivacyBlocked("vault_unavailable") from None


def restore_handles(value: str) -> str:
    """Resolve opaque handles ONLY for local lookups, never for external output."""
    if not ALIAS_RE.search(value):
        return value
    try:
        with _VAULT_LOCK:
            conn, cipher, _ = _vault()
            try:
                def replace(match):
                    row = conn.execute("SELECT value FROM aliases WHERE alias=?", (match[0],)).fetchone()
                    return cipher.decrypt(row[0]).decode() if row else match[0]
                return ALIAS_RE.sub(replace, value)
            finally:
                conn.close()
    except Exception:
        raise PrivacyBlocked("vault_unavailable") from None


def restore_for_local_display(value: str) -> tuple[str, int, int]:
    """Decode one explicitly selected local view, without changing stored text.

    Never call from model, capture, persistence or MCP output paths. Secrets
    have no mappings; a final credential scan also protects older bad labels.
    """
    if not isinstance(value, str) or len(value) > MAX_CHARS:
        raise PrivacyBlocked("payload_too_large")
    if not ALIAS_RE.search(value):
        return value, 0, 0
    restored = missing = 0
    try:
        with _VAULT_LOCK:
            conn, cipher, key = _vault()
            try:
                cache = {}
                parts, position, size = [], 0, 0
                for match in ALIAS_RE.finditer(value):
                    alias = match[0]
                    if alias not in cache:
                        row = conn.execute("SELECT value FROM aliases WHERE alias=?", (alias,)).fetchone()
                        original = cipher.decrypt(row[0]).decode() if row else None
                        if original is not None:
                            label = alias[1:-1].rsplit("_", 1)[0].lower()
                            digest = hmac.new(key, (label + "\0" + original).encode(), hashlib.sha256).hexdigest()[:20]
                            if alias != f"[{label.upper()}_{digest}]":
                                raise ValueError("invalid alias mapping")
                        cache[alias] = original
                    original = cache[alias]
                    replacement = original if original is not None else alias
                    prefix = value[position:match.start()]
                    size += len(prefix) + len(replacement)
                    if size > MAX_CHARS:
                        raise PrivacyBlocked("payload_too_large")
                    parts.extend((prefix, replacement))
                    position = match.end()
                    restored += original is not None
                    missing += original is None
                if size + len(value) - position > MAX_CHARS:
                    raise PrivacyBlocked("payload_too_large")
                parts.append(value[position:])
                result = "".join(parts)
            finally:
                conn.close()
        spans = []
        protected = [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(result)]
        for start, end, label in sorted(rule_spans(result)):
            if label != "secret" or any(a <= start and end <= b for a, b in protected):
                continue
            if spans and start <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
            else:
                spans.append((start, end))
        for start, end in reversed(spans):
            result = result[:start] + "[SECRET]" + result[end:]
        return result, restored, missing
    except PrivacyBlocked:
        raise
    except Exception:
        raise PrivacyBlocked("vault_unavailable") from None


def query_variants(query: str) -> list[str]:
    """Search both legacy originals and newly pseudonymized local records."""
    original = restore_handles(query)
    rewritten = original
    if not (paths.root() / "private" / "content-privacy" / "aliases.sqlite3").exists():
        return list(dict.fromkeys((query, original)))
    try:
        with _VAULT_LOCK:
            conn, cipher, _ = _vault()
            try:
                pairs = [(cipher.decrypt(v).decode(), a) for a, v in conn.execute("SELECT alias,value FROM aliases")]
            finally:
                conn.close()
        for value, alias in sorted(pairs, key=lambda pair: len(pair[0]), reverse=True):
            if len(value) >= 2:
                pattern = re.escape(value)
                if value.isascii() and value.isalnum():
                    pattern = r"(?<!\w)" + pattern + r"(?!\w)"
                rewritten = re.sub(pattern, lambda _, replacement=alias: replacement, rewritten)
        return list(dict.fromkeys((query, original, rewritten)))
    except Exception:
        raise PrivacyBlocked("vault_unavailable") from None


def resolve_memory_path(value: str) -> str:
    """Prefer a literal pseudonymous file; fall back to existing legacy names."""
    from .store import files
    for candidate in query_variants(value):
        try:
            if files.memory_path(candidate).exists():
                return files.memory_path(candidate).name
        except ValueError:
            continue
    return value


def memory_path_patterns(patterns: list[str] | None) -> list[str] | None:
    if patterns is None:
        return None
    from .store import files
    result = []
    for pattern in patterns:
        resolved = resolve_memory_path(pattern)
        candidates = [resolved] if files.memory_path(resolved).exists() else query_variants(pattern)
        for candidate in candidates:
            # SQLite GLOB treats '[' as a character class. Opaque aliases are
            # literal file handles, while caller-supplied '*' patterns remain.
            result.append(ALIAS_RE.sub(lambda m: "[[]" + m[0][1:], candidate))
    return list(dict.fromkeys(result))


def matches_lookup(value: str, selector: str) -> bool:
    """Local substring matching across both stored aliases and legacy values."""
    return any(variant.lower() in value.lower() for variant in query_variants(selector))


def _canonical_key(key: str) -> str:
    return unicodedata.normalize("NFKC", "".join(c for c in key if unicodedata.category(c) != "Cf"))


_SECRET_ASSIGN = r'''(?:["']?(?:\b''' + _SECRET_NAME + r'''|密码|密钥|令牌|恢复码|验证码)["']?)\s*[:=：]\s*'''
_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN (?:[A-Z ]*PRIVATE KEY)-----[\s\S]*?-----END (?:[A-Z ]*PRIVATE KEY)-----"), 0),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b"), 0),
    (re.compile(r"(?i)\b(?:authorization\s*[:=]\s*)?(?:bearer|basic)\s+([A-Za-z0-9._~+/-]{8,}=*)"), 1),
    # Quoted values may contain spaces, escapes, semicolons or newlines.
    (re.compile(r'(?i)' + _SECRET_ASSIGN + r'"((?:\\.|[^"\\])+)"'), 1),
    (re.compile(r"(?i)" + _SECRET_ASSIGN + r"'((?:\\.|[^'\\])+)'") , 1),
    (re.compile(r'''(?i)''' + _SECRET_ASSIGN + r'''["']?([^\s"'`,;&<>}\]]{1,})'''), 1),
    (re.compile(r"(?i)\b(?:set-cookie|cookie)\s*:\s*([^\r\n]+)"), 1),
    (re.compile(r"(?i)[?&#](?:token|access_token|refresh_token|api_key|key|password|secret|session|code|sig|signature|auth|jwt|x-amz-(?:signature|credential|security-token)|x-goog-(?:signature|credential))=([^&#\s]+)"), 1),
    # Credentials in database/Redis/SSH URLs need the same treatment as HTTPS.
    (re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://([^/@\s]*:[^/\s?#]+)@"), 1),
)
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])")
_PHONE = re.compile(r"(?<!\d)(?:\+?86[ -]?)?1[3-9]\d(?:[ \-‐‑‒–—]?\d){8}(?!\d)")
_PERSON_FILE = re.compile(r"\bperson-([^/\n\r:*?\[\]{}<>]+?)\.md\b")
_DOCUMENT_URL = re.compile(r'''(?i)https?://(?:docs\.google\.com/(?:document|spreadsheets|presentation|forms)/d/(?:e/)?|drive\.google\.com/file/d/)[A-Za-z0-9_-]{10,}(?:[^\s<>"'，。；！？]*)''')


def _literal_pattern(value: str):
    pattern = re.escape(value)
    if value[0].isascii() and value[0].isalnum():
        pattern = r"(?<![A-Za-z0-9_])" + pattern
    if value[-1].isascii() and value[-1].isalnum():
        pattern += r"(?![A-Za-z0-9_])"
    return re.compile(pattern)


def _known_spans(text: str) -> list[tuple[int, int, str]]:
    if not (paths.root() / "private" / "content-privacy" / "aliases.sqlite3").exists():
        return []
    try:
        with _VAULT_LOCK:
            conn, cipher, _ = _vault()
            try:
                values = [(alias[1:-1].rsplit("_", 1)[0].lower(), cipher.decrypt(value).decode())
                          for alias, value in conn.execute("SELECT alias,value FROM aliases")]
            finally:
                conn.close()
        return [(m.start(), m.end(), label) for label, value in values
                if label in LABELS and 2 <= len(value) <= 4096
                for m in _literal_pattern(value).finditer(text)]
    except Exception:
        raise PrivacyBlocked("vault_unavailable") from None


def rule_spans(text: str) -> list[tuple[int, int, str]]:
    # Match compatibility forms and invisible formatting without changing the
    # original text or its offsets. One original character may expand to many.
    normalized, positions = [], []
    for index, char in enumerate(text):
        if unicodedata.category(char) == "Cf":
            continue
        value = unicodedata.normalize("NFKC", char)
        normalized.append(value)
        positions.extend([index] * len(value))
    inspected = "".join(normalized)
    spans = [(m.start(group), m.end(group), "secret") for pattern, group in _SECRET_PATTERNS for m in pattern.finditer(inspected)]
    spans.extend((m.start(), m.end(), "private_email") for m in _EMAIL.finditer(inspected))
    spans.extend((m.start(), m.end(), "private_phone") for m in _PHONE.finditer(inspected))
    spans.extend((m.start(1), m.end(1), "private_person") for m in _PERSON_FILE.finditer(inspected))
    spans.extend((m.start(), m.end(), "private_url") for m in _DOCUMENT_URL.finditer(inspected))
    return [(positions[a], positions[b - 1] + 1, label) for a, b, label in spans if a < b]


def _detect(text: str, timeout: float, cfg: Any = None, *,
            forced: list | None = None, local_only: bool = False, scope=None) -> list[tuple[int, int, str]]:
    from . import privacy_scope
    scope = scope or privacy_scope.load()
    if len(text) > MAX_CHARS:
        raise PrivacyBlocked("payload_too_large")
    # Opaque aliases are already inspected. Hide their token-like spelling from
    # the detector while preserving every character offset and line boundary.
    deadline = time.monotonic() + timeout
    household_spans = scope.extra_spans(text)
    anchors = scope.person_anchors(text, household_spans)
    coarse = rule_spans(text) + _known_spans(text)
    if not local_only:
        # Old guessed name spans cannot override an exact registered boundary.
        # Remaining text is still untrusted and MUST pass the model below.
        coarse = privacy_boundaries.narrow_coarse_people(coarse, anchors)
    spans = coarse + (forced or []) + household_spans
    # Propagate local detections BEFORE transport, including credential values
    # copied into a field with no identifying key. Keep Unicode codepoint offsets.
    for value, label in {(text[a:b], label) for a, b, label in spans if b > a}:
        spans.extend((m.start(), m.end(), label) for m in _literal_pattern(value).finditer(text))
    chars = list(PLACEHOLDER_RE.sub(lambda m: " " * len(m[0]), text))
    for start, end, _ in spans:
        chars[start:end] = [c if c in "\r\n" else " " for c in text[start:end]]
    model_text = "".join(chars)
    metrics = []
    def inspect(value):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PrivacyBlocked("inspection_timeout")
        response = _rpc({"op": "detect", "text": value}, remaining, cfg)
        if not isinstance(response, dict) or response.get("sha256") != hashlib.sha256(value.encode()).hexdigest():
            raise PrivacyBlocked("invalid_response")
        rows = response.get("spans")
        if not isinstance(rows, list) or len(rows) > len(value):
            raise PrivacyBlocked("invalid_response")
        result = []
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"start", "end", "label"}
                    or type(row["start"]) is not int or type(row["end"]) is not int
                    or not 0 <= row["start"] < row["end"] <= len(value)
                    or row["label"] not in LABELS):
                raise PrivacyBlocked("invalid_response")
            result.append((row["start"], row["end"], row["label"]))
        metrics.append((response.get("elapsed_ms"), response.get("cache_hit")))
        return result
    if not local_only:
        detected = inspect(model_text)
        spans.extend(privacy_boundaries.review_crossing_people(model_text, detected, anchors, inspect))
        durations, hits = zip(*metrics, strict=True)
        server_ms = sum(durations) if all(type(v) in (int, float) and math.isfinite(v) for v in durations) else None
        cache_hit = all(hits) if all(type(v) is bool for v in hits) else None
        privacy_audit.annotate(server_ms=server_ms, cache_hit=cache_hit)
    # A value recognized in one field must not leak in a less informative
    # duplicate field in this very same request. Secrets stay memory-only.
    recognized = {(text[a:b], label) for a, b, label in spans
                  if 2 <= b - a <= 4096 and not PLACEHOLDER_RE.search(text[a:b])}
    for value, label in recognized:
        spans.extend((m.start(), m.end(), label) for m in _literal_pattern(value).finditer(text))
    # Re-scans must not corrupt placeholders created by earlier privacy boundaries.
    protected = [(m.start(), m.end()) for m in PLACEHOLDER_RE.finditer(text)]
    spans = [s for s in spans if not any(a <= s[0] and s[1] <= b for a, b in protected)]
    merged: list[tuple[int, int, str]] = []
    for start, end, label in sorted(spans):
        if merged and start < merged[-1][1]:
            a, b, prev = merged.pop()
            merged.append((a, max(b, end), "secret" if "secret" in (prev, label) else prev))
        else:
            merged.append((start, end, label))
    return scope.select(text, merged, household_spans)


def sanitize_payload(payload: Any, cfg: Any = None, *, _local_only: bool = False) -> Any:
    """Produce a new safe JSON value. Enabled failures never return the input."""
    if not enabled(cfg):
        return payload
    with privacy_audit.check(local_only=_local_only):
        return _sanitize_payload(payload, cfg, _local_only=_local_only)


def _sanitize_payload(payload: Any, cfg: Any, *, _local_only: bool) -> Any:
    try:
        from . import privacy_scope
        scope = privacy_scope.load()
        payload = scope.expand_confirmed(payload, reinspect_people=not _local_only)
        leaves: dict[str, set[str]] = {}
        def system_time(key, value):
            if not isinstance(value, str):
                return False
            if key == "source":
                return value in ("index", "buffer", "archive")
            if key == "availability":
                return value in ("available", "file_present", "index_only", "stripped", "unverified",
                                 "archived", "archive_unavailable")
            if key == "file_stem":
                return bool(re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}(?:\.\d{1,6})?(?:[pm-]\d{2}-\d{2}|Z)(?:~[a-f0-9]{64})?",
                    value, re.ASCII))
            return key in _TIME_KEYS and _SYSTEM_TIME.fullmatch(value)
        def collect(value, key="text"):
            key = _canonical_key(key)
            if isinstance(value, str):
                if value:
                    leaves.setdefault(value, set()).add(key)
            elif isinstance(value, list):
                for item in value:
                    collect(item, key)
            elif isinstance(value, dict):
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise PrivacyBlocked("unsupported_payload")
                    if key not in IMAGE_KEYS and key not in _STRUCTURAL_KEYS:
                        collect(key, "field_name")
                    if key not in IMAGE_KEYS and not system_time(key, item):
                        collect(item, key)
            elif type(value) in (int, float) and (_NUMBER_KEY.fullmatch(key) or _SECRET_KEY.fullmatch(key)):
                collect(str(value), key)
            elif value is not None and type(value) not in (int, float, bool):
                raise PrivacyBlocked("unsupported_payload")
        collect(payload)
        # Deduplicate repeated AX/S1 strings and make one model request per payload.
        slices = []
        chunks = []
        cursor = 0
        forced = []
        for text, keys in leaves.items():
            prefix = " / ".join(sorted(keys)) + ": "
            chunks.append(prefix + text)
            left = cursor + len(prefix)
            slices.append((text, left, left + len(text)))
            if any(_SECRET_KEY.fullmatch(key) for key in keys) and not PLACEHOLDER_RE.fullmatch(text):
                forced.append((left, left + len(text), "secret"))
            cursor += len(prefix) + len(text) + 2
        combined = "\n\n".join(chunks)
        privacy_audit.annotate(chars=len(combined))
        spans = _detect(combined, _timeout(cfg), cfg, forced=forced,
                        local_only=_local_only, scope=scope) if combined else []
        privacy_audit.annotate(labels=dict(Counter(label for _, _, label in spans)))
        replacements = {}
        for text, left, right in slices:
            if any(_SECRET_KEY.fullmatch(key) for key in leaves[text]) and not PLACEHOLDER_RE.fullmatch(text):
                replacements[text] = "[SECRET]"
                continue
            parts = []
            pos = 0
            for start, end, label in spans:
                if end <= left or start >= right:
                    continue
                a, b = max(start, left) - left, min(end, right) - left
                parts.extend((text[pos:a], _alias(label, text[a:b])))
                pos = b
            parts.append(text[pos:])
            replacements[text] = "".join(parts)
        def rebuild(value, key="text"):
            key = _canonical_key(key)
            if isinstance(value, str):
                return replacements.get(value, value)
            if isinstance(value, list):
                return [rebuild(item, key) for item in value]
            if isinstance(value, dict):
                result = {}
                for field, item in value.items():
                    if field in IMAGE_KEYS:
                        continue
                    safe_field = field if field in _STRUCTURAL_KEYS else replacements.get(field, field)
                    if safe_field in result:
                        raise PrivacyBlocked("unsupported_payload")
                    result[safe_field] = item if system_time(field, item) else rebuild(item, field)
                if isinstance(result.get("value"), str) and "value_length" in result and result["value"] != value.get("value"):
                    result["value_length"] = len(result["value"])
                return result
            if type(value) in (int, float) and (_NUMBER_KEY.fullmatch(key) or _SECRET_KEY.fullmatch(key)):
                safe = replacements.get(str(value), str(value))
                return value if safe == str(value) else safe
            return value
        result = rebuild(payload)
        if privacy_scope.load().revision != scope.revision:
            raise PrivacyBlocked("scope_changed")
        if not _local_only:
            _record_state("ready", len(spans))
        return result
    except PrivacyBlocked as exc:
        _record_state(exc.code)
        raise
    except Exception:
        _record_state("inspection_failed")
        raise PrivacyBlocked() from None


def capture_projection(payload: dict) -> dict:
    projected = {k: v for k, v in payload.items()
                 if k not in {"ax_tree", "ax_metadata"} and k not in IMAGE_KEYS}
    if projected.get("visible_text") is None and payload.get("ax_tree"):
        from .capture.ax_models import ax_tree_to_markdown
        projected["visible_text"] = ax_tree_to_markdown(payload["ax_tree"])
    return projected


def sanitize_capture(payload: dict, cfg: Any) -> dict:
    if not enabled(cfg):
        return payload
    from . import privacy_scope
    revision = privacy_scope.load().revision
    if isinstance(payload, InspectedCapture) and getattr(payload, "_scope_revision", None) == revision:
        return payload
    # The full raw AX tree is a duplicate, unbounded source of hidden text. Keep
    # only the inspected S1 projection. Images need their own pixel inspection.
    projected = capture_projection(payload)
    with privacy_audit.scope("capture", "storage"):
        result = sanitize_payload(projected, cfg)
    result["content_privacy"] = {"policy": POLICY_VERSION, "images_omitted": True}
    if privacy_scope.load().revision != revision:
        raise PrivacyBlocked("scope_changed")
    inspected = InspectedCapture(result)
    inspected._scope_revision = revision
    return inspected


def sanitize_messages(messages: list[dict], cfg: Any) -> list[dict]:
    if not enabled(cfg):
        return messages
    from . import privacy_scope
    revision = privacy_scope.load().revision
    safe = copy.deepcopy(messages)
    for message in safe:
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            # No image/base64 or opaque multimodal payload can pass a text filter.
            raise PrivacyBlocked("image_not_inspected")
        if content:
            message["content"] = sanitize_payload(content, cfg)
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if arguments:
                try:
                    parsed = json.loads(arguments)
                except (ValueError, TypeError):
                    raise PrivacyBlocked("unsupported_payload") from None
                function["arguments"] = json.dumps(sanitize_payload(parsed, cfg), ensure_ascii=False)
    if privacy_scope.load().revision != revision:
        raise PrivacyBlocked("scope_changed")
    return safe


def sanitize_response(response: Any, cfg: Any) -> Any:
    if not enabled(cfg):
        return response
    from . import privacy_scope
    revision = privacy_scope.load().revision
    for choice in response.choices:
        msg = choice.message
        if msg.content:
            try:
                structured = json.loads(msg.content)
            except (ValueError, TypeError):
                structured = None
            if isinstance(structured, (dict, list)):
                msg.content = json.dumps(sanitize_payload(structured, cfg), ensure_ascii=False)
            else:
                msg.content = sanitize_payload(msg.content, cfg)
        for call in msg.tool_calls or []:
            call.function.arguments = json.dumps(
                sanitize_payload(json.loads(call.function.arguments), cfg), ensure_ascii=False)
    if privacy_scope.load().revision != revision:
        raise PrivacyBlocked("scope_changed")
    return response
