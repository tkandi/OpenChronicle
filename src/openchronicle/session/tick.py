"""Async daemon wiring for the session/reducer pipeline.

Daemon tasks and their recovery helpers live here:

  * ``run_check_cuts`` — calls ``SessionManager.check_cuts`` every
    ``session.tick_seconds`` so idle gaps / soft cuts fire even when
    the dispatcher is quiet.
  * ``run_daily_safety_net`` — once per local day at HH:MM (from
    ``reducer.daily_tick_hour/minute``), force-ends the currently open
    session, retries any ``failed`` sessions, and covers the edge case
    where the process was offline across midnight.
  * ``run_retry_tick`` — one due summary/classification job per minute,
    including interrupted ended sessions and persisted classification work.
  * ``build_manager`` — factory that wires ``on_session_end`` to
    persist a ``sessions`` row and spawn the S2 reducer thread.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from time import monotonic

from .. import content_privacy
from ..config import Config, validate_backlog_retry_interval
from ..logger import get
from ..store import fts
from ..timeline import store as timeline_store
from ..writer import classifier as classifier_mod
from ..writer import session_reducer
from . import store as session_store
from .manager import SessionManager

logger = get("openchronicle.session")


def classify_reduced(cfg: Config, result: session_reducer.ReduceResult) -> None:
    """Resume terminal classification, including a failed prior classifier."""
    if (not result.is_final or not (result.written or result.succeeded)
            or result.start_time is None or result.end_time is None):
        return
    with session_store.processing_lock(result.session_id):
        with fts.cursor() as conn:
            row = session_store.get_by_id(conn, result.session_id)
        if (row and row.classified_end and row.classified_end >= result.end_time
                and not result.written and row.last_error != session_store.CLASSIFICATION_PENDING):
            return
        try:
            classified = classifier_mod.classify_after_reduce(
                cfg, session_id=result.session_id,
                event_daily_path=result.path or f"event-{result.start_time:%Y-%m-%d}.md",
                just_written_entry_id=result.entry_id,
                session_start=result.start_time, session_end=result.end_time,
                window_start=row.classified_end if row else None,
            )
            if classified.committed or classified.skipped_reason == "no session entries in window":
                with fts.cursor() as conn:
                    session_store.set_classified_end(
                        conn, result.session_id, max(row.classified_end if row and row.classified_end else result.end_time, result.end_time),
                    )
                logger.info("terminal classification completed: entries=%d", len(classified.written_ids))
                return
        except Exception as exc:  # noqa: BLE001
            logger.warning("terminal classifier failed (%s)", type(exc).__name__)
        with fts.cursor() as conn:
            session_store.mark_classification_pending(
                conn, result.session_id, next_retry_at=datetime.now().astimezone() + timedelta(minutes=5),
            )


def retry_once(cfg: Config) -> int:
    """One bounded due job; no backlog-sized burst of cloud/GPU requests."""
    if not cfg.reducer.enabled:
        return 0
    if content_privacy.enabled(cfg):
        try:
            content_privacy._rpc({"op": "health"}, 2, cfg)
        except content_privacy.PrivacyBlocked:
            return 0
    with fts.cursor() as conn:
        row = session_store.next_retry_work(conn, now=datetime.now().astimezone())
    if row is None:
        return 0
    with session_store.processing_lock(row.id):
        with fts.cursor() as conn:
            fresh = session_store.get_by_id(conn, row.id)
        if fresh is None or (fresh.status == "reduced" and fresh.last_error != session_store.CLASSIFICATION_PENDING):
            return 0
        if fresh.next_retry_at and fresh.next_retry_at > datetime.now().astimezone():
            return 0
        row = fresh
        if row.status == "reduced":
            with fts.cursor() as conn:
                if not session_store.reserve_classification_retry(conn, row.id):
                    return 0
            result = session_reducer.ReduceResult(
                session_id=row.id, succeeded=True, written=False,
                start_time=row.start_time, end_time=row.end_time,
            )
        else:
            result = session_reducer.reduce_session(
                cfg, session_id=row.id, start_time=row.start_time, end_time=row.end_time,
            )
        classify_reduced(cfg, result)
    return 1


def _defer_backlog_retry(cfg: Config, elapsed: float) -> bool:
    interval = validate_backlog_retry_interval(cfg.session.backlog_retry_interval_minutes) * 60
    if interval <= 0 or elapsed >= interval or not cfg.model_for("timeline").llama_cpp:
        return False
    with fts.cursor() as conn:
        cursor = timeline_store.get_scan_end(conn)
    return cursor is not None and datetime.now().astimezone() - cursor > timedelta(minutes=30)


async def run_retry_tick(cfg: Config) -> None:
    """Check due summary/classification work every minute, one item per pass."""
    logger.info("session retry loop started (every 60s, one job per pass)")
    last_retry = monotonic()
    while True:
        await asyncio.sleep(60)
        try:
            if await asyncio.to_thread(_defer_backlog_retry, cfg, monotonic() - last_retry):
                continue
            count = await asyncio.to_thread(retry_once, cfg)
            if count:
                last_retry = monotonic()
                logger.info("session retry pass completed: jobs=%d", count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("session retry pass failed (%s)", type(exc).__name__)


def build_manager(cfg: Config) -> SessionManager:
    """Construct a SessionManager whose end-callback wires the reducer."""

    def _on_start(session_id: str, start: datetime) -> None:
        """Persist an 'active' row immediately so crashes are recoverable."""
        with fts.cursor() as conn:
            session_store.insert(
                conn,
                session_store.SessionRow(
                    id=session_id, start_time=start, status="active",
                ),
            )

    def _on_end(session_id: str, start: datetime, end: datetime) -> None:
        with fts.cursor() as conn:
            existing = session_store.get_by_id(conn, session_id)
            if existing is None:
                session_store.insert(
                    conn,
                    session_store.SessionRow(
                        id=session_id, start_time=start, end_time=end, status="ended",
                    ),
                )
            else:
                session_store.mark_ended(conn, session_id, end)

        if not cfg.reducer.enabled:
            logger.info("reducer disabled — session %s stored without reduce", session_id)
            return

        if cfg.model_for("reducer").llama_cpp:
            # The regular retry worker consumes the durable ended rows one
            # at a time, after closed timeline windows can cover the session.
            return

        session_reducer.reduce_session_async(
            cfg,
            session_id=session_id,
            start_time=start,
            end_time=end,
            on_done=_after_reduce,
        )

    def _after_reduce(result: session_reducer.ReduceResult) -> None:
        classify_reduced(cfg, result)

    return SessionManager(
        gap_minutes=cfg.session.gap_minutes,
        soft_cut_minutes=cfg.session.soft_cut_minutes,
        max_session_hours=cfg.session.max_session_hours,
        on_session_start=_on_start,
        on_session_end=_on_end,
    )


async def run_check_cuts(cfg: Config, manager: SessionManager) -> None:
    """Periodic check_cuts tick."""
    interval = max(5, int(cfg.session.tick_seconds))
    logger.info("session check_cuts loop started (every %ds)", interval)
    while True:
        try:
            await asyncio.to_thread(manager.check_cuts)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("session check_cuts failed: %s", exc, exc_info=True)
        await asyncio.sleep(interval)


async def run_flush_tick(cfg: Config, manager: SessionManager) -> None:
    """Incremental reducer tick for the active session.

    Every ``session.flush_minutes`` (min 5) checks for an active session and
    reduces any closed timeline blocks since the last flush into a partial
    entry in the event-daily file. Classifier is not fired here — it only
    runs on the terminal reduce at session end.
    """
    if not cfg.reducer.enabled:
        logger.info("flush tick loop not started (reducer disabled)")
        return
    interval = max(300, int(cfg.session.flush_minutes) * 60)
    logger.info("session flush loop started (every %ds)", interval)
    while True:
        try:
            await asyncio.sleep(interval)
            snap = manager.current_snapshot()
            if snap is None:
                continue
            session_id, session_start = snap
            await asyncio.to_thread(
                session_reducer.flush_active_session,
                cfg,
                session_id=session_id,
                session_start=session_start,
                now=datetime.now().astimezone(),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("session flush tick failed: %s", exc, exc_info=True)


async def run_classifier_tick(cfg: Config, manager: SessionManager) -> None:
    """Periodic durable-fact classification for the active session.

    Every ``classifier.interval_minutes`` (min 5) checks for an active
    session and classifies any event-daily entries tagged with the
    session that have landed since the last classifier pass. The
    terminal reduce runs its own catch-up for the trailing window, so
    this tick is a pure incremental step — no effect at session end.
    """
    if not cfg.reducer.enabled:
        logger.info("classifier tick loop not started (reducer disabled)")
        return
    interval = max(300, int(cfg.classifier.interval_minutes) * 60)
    logger.info("classifier tick loop started (every %ds)", interval)
    while True:
        try:
            await asyncio.sleep(interval)
            snap = manager.current_snapshot()
            if snap is None:
                continue
            session_id, session_start = snap
            now = datetime.now().astimezone()
            event_daily_name = f"event-{session_start.strftime('%Y-%m-%d')}.md"

            window_start = session_start
            with fts.cursor() as conn:
                row = session_store.get_by_id(conn, session_id)
                if row and row.classified_end:
                    window_start = row.classified_end

            if now - window_start < timedelta(seconds=interval):
                continue

            result = await asyncio.to_thread(
                classifier_mod.classify_window,
                cfg,
                session_id=session_id,
                event_daily_path=event_daily_name,
                start=window_start,
                end=now,
                include_prior_day=window_start == session_start,
            )

            if result.committed and result.written_ids:
                logger.info(
                    "classifier tick %s: wrote %d entries into %s",
                    session_id,
                    len(result.written_ids),
                    ", ".join(result.created_paths) or "existing files",
                )
            elif result.skipped_reason:
                logger.info(
                    "classifier tick %s: skipped (%s)",
                    session_id, result.skipped_reason,
                )
            elif result.committed:
                logger.info("classifier tick %s: committed with no writes", session_id)
            else:
                logger.info("classifier tick %s: incomplete, retaining window", session_id)

            if result.committed or (result.skipped_reason and not cfg.model_for("classifier").llama_cpp):
                with fts.cursor() as conn:
                    session_store.set_classified_end(conn, session_id, now, active_only=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("classifier tick failed: %s", exc, exc_info=True)


def _seconds_until_next_local(hour: int, minute: int) -> float:
    """Seconds from now until the next local-time HH:MM."""
    now = datetime.now().astimezone()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return (target - now).total_seconds()


async def run_daily_safety_net(cfg: Config, manager: SessionManager) -> None:
    """Once per local day at HH:MM, force-end open session + retry failed."""
    hour = cfg.reducer.daily_tick_hour
    minute = cfg.reducer.daily_tick_minute
    logger.info("daily safety-net loop started (fires at %02d:%02d local)", hour, minute)
    while True:
        try:
            wait = _seconds_until_next_local(hour, minute)
            await asyncio.sleep(wait)
            logger.info("daily safety-net tick: force-ending open session + reducing pending rows")
            await asyncio.to_thread(manager.force_end, reason="daily-safety-net")
            if cfg.reducer.enabled and not cfg.model_for("reducer").llama_cpp:
                # Give the just-force-ended session's async reducer thread a
                # chance to finish before the catch-up pass would re-process it.
                await asyncio.sleep(2)
                results = await asyncio.to_thread(session_reducer.reduce_all_pending, cfg)
                for result in results:
                    await asyncio.to_thread(classify_reduced, cfg, result)
            # Truncate the WAL sidecar after the heavy daily writes settle —
            # auto-checkpoint resets the WAL pointer but never shrinks the
            # file, so without this the sidecar drifts unbounded.
            try:
                busy, log_pages, ckpt_pages = await asyncio.to_thread(fts.checkpoint)
                logger.info(
                    "daily wal_checkpoint(TRUNCATE): busy=%d log=%d checkpointed=%d",
                    busy, log_pages, ckpt_pages,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("daily wal_checkpoint failed: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("daily safety-net failed: %s", exc, exc_info=True)
            # Sleep a minute so a tight error loop doesn't hammer the CPU.
            await asyncio.sleep(60)
