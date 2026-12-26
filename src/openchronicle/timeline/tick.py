"""Periodic tick that builds closed timeline windows into TimelineBlocks.

Wall-clock-aligned so windows always line up at :00/:05/:10/... regardless
of when the tick fires. Idempotent via ``store.has_window`` — safe to
re-run or re-schedule. Runs as an asyncio task inside the daemon.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from threading import Event
from time import monotonic

from .. import content_privacy, privacy_pending
from ..capture import scheduler as capture_scheduler
from ..config import Config
from ..logger import get
from ..session.store import processing_lock
from ..store import fts
from ..writer import llama_cpp
from . import aggregator, store

logger = get("openchronicle.timeline")

# How often to wake up and check for new closed windows. Slightly smaller
# than the window length so closed windows are picked up within one window
# of real time.
_TICK_INTERVAL_SECONDS = 60


def _now() -> datetime:
    return datetime.now().astimezone()


def _run_once(cfg: Config, stopping: Event | None = None) -> int:
    if cfg.model_for("timeline").llama_cpp:
        with processing_lock("llama.cpp timeline tick"):
            return _scan_windows(cfg, stopping)
    return _scan_windows(cfg)


def _scan_windows(cfg: Config, stopping: Event | None = None) -> int:
    recovery_floor = None
    generation = None
    if content_privacy.enabled(cfg):
        # Offline inspection cannot produce any block. Avoid scanning days of
        # empty windows before rediscovering the same unavailable dependency.
        content_privacy._rpc({"op": "health"}, 2, cfg)
        privacy_pending.drain(cfg, capture_scheduler._write_capture)
        queue = privacy_pending.stats(cfg)
        recovery_floor, generation = queue.get("recovery_floor"), queue.get("generation", 0)
    window_minutes = cfg.timeline.window_minutes
    lookback_minutes = cfg.timeline.cold_lookback_minutes
    now = _now()
    current_floor = store.floor_to_window(now, window_minutes)

    with fts.cursor() as conn:
        ends = [v for v in (store.get_latest_end(conn), store.get_scan_end(conn)) if v is not None]
        latest_end = max(ends) if ends else None
        if latest_end is None:
            # First run — only build windows within the lookback horizon
            # so we don't LLM-process hours of backfill on startup.
            latest_end = current_floor - timedelta(minutes=lookback_minutes)

        cursor = store.floor_to_window(latest_end, window_minutes)
        if cursor < latest_end:
            cursor = latest_end
        if recovery_floor is not None:
            recovered = datetime.fromtimestamp(recovery_floor, tz=now.tzinfo)
            cursor = min(cursor, store.floor_to_window(recovered, window_minutes))

        step = timedelta(minutes=window_minutes)
        produced = 0
        initial_cursor = cursor
        capture_index = aggregator.CaptureIndex(conn)
        try:
            while cursor + step <= current_floor and (stopping is None or not stopping.is_set()):
                window_start = cursor
                window_end = cursor + step
                kwargs = {"stopping": stopping} if stopping is not None else {}
                block = aggregator.produce_block_for_window(
                    cfg, conn, start=window_start, end=window_end, capture_index=capture_index, **kwargs,
                )
                if block is not None:
                    produced += 1
                    if cfg.model_for("timeline").llama_cpp and not content_privacy.enabled(cfg):
                        store.set_scan_end(conn, window_end)
                cursor = window_end
        finally:
            # Only completed windows move the cursor. A concurrent enqueue
            # keeps its recovery floor so a later snapshot includes it.
            if cursor > initial_cursor:
                store.set_scan_end(conn, cursor)
                if content_privacy.enabled(cfg):
                    privacy_pending.finish_recovery(cursor, generation=generation, start=initial_cursor,
                                                    complete=cursor >= current_floor)
        return produced


async def run_forever(cfg: Config) -> None:
    """Daemon task: every minute, materialise any closed windows."""
    logger.info(
        "timeline loop started (window=%d min, tick=%d s)",
        cfg.timeline.window_minutes, _TICK_INTERVAL_SECONDS,
    )
    blocked_reason = None
    delay = _TICK_INTERVAL_SECONDS
    stopping = Event() if cfg.model_for("timeline").llama_cpp else None
    while True:
        started = monotonic()
        completed_work = False
        try:
            if stopping is None:
                produced = await asyncio.to_thread(_run_once, cfg)
            else:
                produced = await asyncio.to_thread(_run_once, cfg, stopping)
            if blocked_reason:
                logger.info("timeline: privacy inspection recovered")
            blocked_reason = None
            delay = _TICK_INTERVAL_SECONDS
            if produced:
                logger.info("timeline: produced %d block(s) this tick", produced)
            # Clean buffer files once the aggregator has absorbed them —
            # safe cutoff is the newest block's end_time.
            try:
                with fts.cursor() as conn:
                    safe_end = (store.get_scan_end(conn) if cfg.model_for("timeline").llama_cpp
                                else store.get_latest_end(conn))
                if safe_end is not None or not cfg.model_for("timeline").llama_cpp:
                    stats = await asyncio.to_thread(
                        capture_scheduler.cleanup_buffer,
                        cfg.capture.buffer_retention_hours,
                        safe_end.isoformat() if safe_end else None,
                        screenshot_retention_hours=cfg.capture.screenshot_retention_hours,
                        max_mb=cfg.capture.buffer_max_mb,
                    )
                    if any(stats.values()):
                        logger.info(
                            "timeline: buffer hygiene deleted=%d stripped=%d evicted=%d",
                            stats["deleted"], stats["stripped"], stats["evicted"],
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("timeline: buffer cleanup failed: %s", exc)
            completed_work = bool(produced)
        except asyncio.CancelledError:
            if stopping is not None:
                stopping.set()
            raise
        except content_privacy.PrivacyBlocked as exc:
            if blocked_reason != exc.code:
                logger.warning("timeline waiting for privacy inspection: %s", exc.code)
            blocked_reason = exc.code
            delay = min(300, delay * 2)
        except llama_cpp.RouteError as exc:
            logger.warning("timeline: window remains pending (%s)", exc)
            delay = min(300, delay * 2)
        except Exception as exc:  # noqa: BLE001
            logger.error("timeline tick failed: %s", exc, exc_info=True)
        # A long successful pass has already used its minute. Start a fresh
        # snapshot so newly closed windows do not wait an extra minute.
        remaining = delay - (monotonic() - started) if completed_work else delay
        await asyncio.sleep(max(0.0, remaining))


def tick_now(cfg: Config) -> int:
    """Synchronous one-shot — for CLI debug. Returns blocks produced."""
    return _run_once(cfg)
