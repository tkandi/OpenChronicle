"""Content-free dependency/queue health and native notification handoff."""
from __future__ import annotations

import asyncio
import json
import os
import time

from . import content_privacy, paths, privacy_pending
from .logger import get
from .model_failures import record_model_failure

logger = get("openchronicle.daemon")


class PrivacyPipelineWarning(RuntimeError):
    pass


def read() -> dict:
    try:
        raw = (paths.runtime_dir() / "pipeline-health.json").read_bytes()
        value = json.loads(raw) if len(raw) < 32_000 else {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def check_once(cfg) -> dict:
    if not content_privacy.enabled(cfg):
        return {"state": "disabled", "alerts": []}
    privacy_pending.prune(cfg)
    status = content_privacy.status(cfg)
    queue = status.get("pending", {})
    previous, now = read(), time.time()
    blocked = status.get("state") != "ready"
    outage_since = (previous.get("outage_since") or now) if blocked else None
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
    if queue.get("count", 0) >= privacy_pending.MAX_ITEMS * .8 or queue.get("bytes", 0) >= privacy_pending.MAX_BYTES * .8:
        alerts.append({"code": "queue_capacity", "message":
                       "加密队列已达到容量上限的 80%，继续积压会淘汰旧记录。"})
    notified = previous.get("notified", {})
    for alert in alerts:
        old = notified.get(alert["code"], {})
        # Historical loss is notified once, then only if its counter grows.
        changed_loss = alert["code"] != "records_lost" or lost > old.get("count", -1)
        if (changed_loss and now-old.get("time", 0) >= 3600
                and record_model_failure(stage="privacy", model="openai/privacy-filter",
                                         error=PrivacyPipelineWarning(alert["message"]))):
            notified[alert["code"]] = {"time": now, "count": lost}
    if not blocked:
        notified.pop("privacy_unavailable", None)
    if not queue.get("expiring_within_6h", 0):
        notified.pop("queue_expiring", None)
    snapshot = {"time": now, "state": status.get("state"), "reason": status.get("reason"),
                "pending_count": queue.get("count", 0),
                "outage_since": outage_since,
                "last_ready_at": previous.get("last_ready_at") if blocked else now,
                "alerts": alerts, "notified": notified}
    target = paths.runtime_dir() / "pipeline-health.json"
    temp = target.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(snapshot, stream, ensure_ascii=False)
    os.replace(temp, target)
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
