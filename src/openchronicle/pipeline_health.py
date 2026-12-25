"""Content-free dependency/queue health and native notification handoff."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

from . import content_privacy, paths, privacy_pending
from .logger import get
from .model_failures import record_model_failure

logger = get("openchronicle.daemon")


class PrivacyPipelineWarning(RuntimeError):
    pass


FRESH_SECONDS = 180
_ALERTS = ("privacy_unavailable", "queue_expiring", "queue_capacity", "records_lost")


def _timestamp(value, now):
    return type(value) in (float, int) and 0 < value <= now


def _count(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _load(path, limit=32_000):
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit)
            modified = os.fstat(stream.fileno()).st_mtime_ns
        value = json.loads(raw) if len(raw) < limit else {}
        return (value, modified) if isinstance(value, dict) else ({}, 0)
    except (OSError, ValueError, RecursionError):
        return {}, 0


def _fresh(data, modified, now):
    stamp = data.get("time")
    if not _timestamp(stamp, now) or now - stamp >= FRESH_SECONDS:
        return False
    # Don't revive a short-lived diagnostic from the last daemon or configuration.
    for marker in (paths.config_file(), paths.pid_file()):
        try:
            generation = marker.stat().st_mtime_ns
            if generation > modified:
                return False
            if marker == paths.config_file() and data.get("config_mtime_ns", generation) != generation:
                return False
        except FileNotFoundError:
            if marker == paths.config_file() and "config_mtime_ns" in data:
                return False
            continue
        except OSError:
            return False
    return True


def recent_inspection_failure() -> str | None:
    data, modified = _load(paths.runtime_dir() / "content-privacy-status.json", 1024)
    code = data.get("state")
    if (isinstance(code, str) and content_privacy.PrivacyBlocked(code).code == code
            and _fresh(data, modified, time.time())):
        return code
    return None


def _valid(data, modified, now):
    alerts = data.get("alerts", [])
    return (_fresh(data, modified, now) and data.get("state") in ("ready", "blocked")
            and _count(data.get("pending_count", 0)) and isinstance(alerts, list)
            and all(isinstance(a, dict) and a.get("code") in _ALERTS
                    and isinstance(a.get("message"), str) and a["message"].strip() for a in alerts))


def _near_capacity(queue):
    return (queue.get("count", 0) >= privacy_pending.MAX_ITEMS * .8
            or queue.get("bytes", 0) >= privacy_pending.MAX_BYTES * .8)


def read(cfg=None, *, live=None, queue=None) -> dict:
    """Only present current alarms. The queue owns pending and lifetime loss counts."""
    if not content_privacy.enabled(cfg):
        return {"state": "disabled", "alerts": []}
    data, modified = _load(paths.runtime_dir() / "pipeline-health.json")
    if not _valid(data, modified, time.time()):
        return {}
    if live is not None:
        if data["state"] != live.get("state"):
            return {}
        queue = live.get("pending")
    active = set(_ALERTS)
    if data["state"] != "blocked":
        active.discard("privacy_unavailable")
    if queue is not None:
        data["pending_count"] = queue.get("count", 0)
        if not _near_capacity(queue):
            active.discard("queue_capacity")
        if not queue.get("expiring_within_6h"):
            active.discard("queue_expiring")
        if not (queue.get("expired") or queue.get("evicted")):
            active.discard("records_lost")
    data["alerts"] = [a for a in data.get("alerts", []) if a["code"] in active]
    return data


def _store(snapshot):
    target = paths.runtime_dir() / "pipeline-health.json"
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".pipeline-health-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(snapshot, stream, ensure_ascii=False)
        os.replace(temp, target)
    finally:
        Path(temp).unlink(missing_ok=True)


def check_once(cfg) -> dict:
    enabled = content_privacy.enabled(cfg)
    revision = {}
    if paths.config_file().is_file():
        revision = {"config_mtime_ns": paths.config_file().stat().st_mtime_ns}
    if enabled and revision:
        # A running daemon may retain its pre-edit configuration until restarted.
        enabled = content_privacy.enabled()
    if enabled:
        privacy_pending.prune(cfg)
        status = content_privacy.status(cfg)
    previous, modified = _load(paths.runtime_dir() / "pipeline-health.json")
    now = time.time()
    current = enabled and _valid(previous, modified, now)
    # Only cumulative loss deduplication survives a gap/restart or disabled mode.
    events = previous.get("notified")
    notified = {
        code: event for code, event in (events.items() if isinstance(events, dict) else ())
        if code in _ALERTS and (current or code == "records_lost")
        and isinstance(event, dict) and _timestamp(event.get("time"), now) and _count(event.get("count"))
    }
    if not enabled:
        snapshot = {**revision, "time": now, "state": "disabled", "alerts": [], "notified": notified}
        _store(snapshot)
        if (paths.runtime_dir() / "content-privacy-status.json").exists():
            content_privacy._record_state("disabled")
        return snapshot
    if not current:
        previous = {}
    queue = status.get("pending", {})
    blocked = status.get("state") != "ready"
    since = previous.get("outage_since")
    same_outage = previous.get("state") == "blocked" and _timestamp(since, previous["time"])
    outage_since = (since if same_outage else now) if blocked else None
    alerts = []
    if blocked and (now-outage_since >= 120 or (queue.get("oldest_age_seconds") or 0) >= 120):
        alerts.append({"code": "privacy_unavailable", "message":
                       "隐私检查服务不可用，采集正在加密排队，时间线和摘要等待恢复。"})
    if queue.get("expiring_within_6h", 0):
        alerts.append({"code": "queue_expiring", "message":
                       f"加密队列有 {queue['expiring_within_6h']} 条记录将在 6 小时内过期或已到期，请恢复隐私服务。"})
    lost = queue.get("expired", 0) + queue.get("evicted", 0)
    if lost:
        alerts.append({"code": "records_lost", "message":
                       f"加密队列累计清理 {lost} 条记录；存在采集缺口，请在隐私控制台查看。"})
    if _near_capacity(queue):
        alerts.append({"code": "queue_capacity", "message":
                       "加密队列已达到容量上限的 80%，继续积压会淘汰旧记录。"})
    if not _near_capacity(queue):
        notified.pop("queue_capacity", None)
    if not blocked:
        notified.pop("privacy_unavailable", None)
    if not queue.get("expiring_within_6h", 0):
        notified.pop("queue_expiring", None)
    snapshot = {**revision, "time": now, "state": status.get("state"), "reason": status.get("reason"),
                "pending_count": queue.get("count", 0),
                "outage_since": outage_since,
                "last_ready_at": previous.get("last_ready_at") if blocked else now,
                "alerts": alerts, "notified": notified}
    # Publish before appending events so the menu can validate them even on an immediate poll.
    _store(snapshot)
    delivered = False
    for alert in alerts:
        old = notified.get(alert["code"], {})
        # Historical loss is notified once, then only if its counter grows.
        changed_loss = alert["code"] != "records_lost" or lost > old.get("count", -1)
        if (changed_loss and (not old or now - old["time"] >= 3600)
                and record_model_failure(stage="privacy", model="openai/privacy-filter",
                                         error=PrivacyPipelineWarning(alert["message"]))):
            delivered = True
            notified[alert["code"]] = {"time": now, "count": lost}
    if delivered:
        _store(snapshot)
    if previous.get("state") != snapshot["state"]:
        logger.info("privacy pipeline state: %s", snapshot["state"])
    return snapshot


async def run_forever(cfg) -> None:
    while True:
        try:
            await asyncio.to_thread(check_once, cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("pipeline health check failed (%s)", type(exc).__name__)
        await asyncio.sleep(60)
