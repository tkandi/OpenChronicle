import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from openchronicle import content_privacy, paths, pipeline_health, privacy_pending
from openchronicle.config import CaptureConfig, Config
from openchronicle.config_editor import ConfigEditorError, validate_mapping
from openchronicle.session import store as session_store
from openchronicle.store import fts
from openchronicle.timeline import aggregator, store, tick
from openchronicle.writer import session_reducer


@pytest.fixture
def cfg(ac_root, monkeypatch):
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled=true\n")
    monkeypatch.setattr(content_privacy, "_rpc", lambda *a, **kw: {"ok": True})
    privacy_pending._RETRY_AT.clear()
    return Config(capture=CaptureConfig(content_privacy_enabled=True))


def enqueue(stamp, identifier="synthetic"):
    with privacy_pending._db() as conn, conn:
        conn.execute("INSERT INTO pending VALUES (?,?,?)", (identifier, stamp, b"synthetic-ciphertext"))
        conn.execute("INSERT OR REPLACE INTO state VALUES ('recovery_floor',?)", (stamp,))
        privacy_pending._bump(conn, "generation", 1)


def test_retention_is_configurable_and_status_does_not_expire(cfg, monkeypatch):
    now = datetime.now(UTC).timestamp()
    enqueue(now - 48*3600)
    assert privacy_pending.stats(cfg)["count"] == 1
    cfg.capture.content_privacy_retention_hours = 168
    privacy_pending.prune(cfg)
    stats = privacy_pending.stats(cfg)
    assert stats["count"] == 1 and stats["retention_hours"] == 168
    assert stats["expiring_within_6h"] == 0
    cfg.capture.content_privacy_retention_hours = 24
    privacy_pending.prune(cfg)
    stats = privacy_pending.stats(cfg)
    assert stats["count"] == 0 and stats["expired"] == 1
    assert stats["loss_ranges"][0]["count"] == 1
    assert stats["unlocated_losses"] == 0
    assert "不能据此推断没有活动" in privacy_pending.loss_notice(
        datetime.fromtimestamp(now-49*3600, UTC), datetime.fromtimestamp(now-47*3600, UTC))


@pytest.mark.parametrize("value", [0, -1, 721, True, "168", 1.5])
def test_invalid_retention_rejected(value):
    with pytest.raises(ValueError):
        CaptureConfig(content_privacy_retention_hours=value)
    with pytest.raises(ConfigEditorError):
        validate_mapping({"capture": {"content_privacy_retention_hours": value}})


def test_offline_tick_never_scans_buffer_or_advances_progress(cfg, monkeypatch):
    def offline(*args):
        raise content_privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(content_privacy, "_rpc", offline)
    monkeypatch.setattr(aggregator, "CaptureIndex", lambda: pytest.fail("scanned while offline"))
    with pytest.raises(content_privacy.PrivacyBlocked):
        tick._run_once(cfg)
    with fts.cursor() as conn:
        assert store.get_scan_end(conn) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("blocked", "delay"), [(False, 0), (True, 120)])
async def test_timeline_long_success_uses_its_interval_but_blocked_retry_backs_off(
    cfg, monkeypatch, blocked, delay,
):
    clock = iter([0, 75])
    waits = []

    def run_once(_cfg):
        if blocked:
            raise content_privacy.PrivacyBlocked("detector_busy")
        return 1

    async def sleep(seconds):
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(tick, "monotonic", lambda: next(clock))
    monkeypatch.setattr(tick, "_run_once", run_once)
    monkeypatch.setattr(tick.capture_scheduler, "cleanup_buffer", lambda *a, **k: {})
    monkeypatch.setattr(tick.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await tick.run_forever(cfg)
    assert waits == [delay]


def test_empty_windows_are_checkpointed_with_one_directory_scan(cfg, monkeypatch):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    monkeypatch.setattr(tick, "_now", lambda: now)
    calls = []
    original = Path.iterdir
    def counted(path):
        if path == paths.capture_buffer_dir():
            calls.append(path)
        return original(path)
    monkeypatch.setattr(Path, "iterdir", counted)
    assert tick._run_once(cfg) == 0
    assert len(calls) == 1
    with fts.cursor() as conn:
        assert store.get_scan_end(conn) == now
    monkeypatch.setattr(aggregator, "produce_block_for_window", lambda *a, **kw: pytest.fail("replayed completed empty window"))
    assert tick._run_once(cfg) == 0


def test_failed_window_keeps_progress_at_last_completed_boundary(cfg, monkeypatch):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(minutes=3)
    with privacy_pending._db() as conn, conn:
        conn.execute("INSERT INTO state VALUES ('recovery_floor',?)", (start.timestamp(),))
    monkeypatch.setattr(tick, "_now", lambda: now)
    cfg.timeline.cold_lookback_minutes = 1
    seen = []
    def produce(*args, **kwargs):
        seen.append(kwargs["start"])
        if len(seen) == 2:
            raise content_privacy.PrivacyBlocked("inspection_timeout")
    monkeypatch.setattr(aggregator, "produce_block_for_window", produce)
    with pytest.raises(content_privacy.PrivacyBlocked):
        tick._run_once(cfg)
    expected = start + timedelta(minutes=1)
    with fts.cursor() as conn:
        assert store.get_scan_end(conn) == expected
    assert privacy_pending.stats(cfg)["recovery_floor"] == expected.timestamp()


def test_concurrent_enqueue_prevents_recovery_floor_from_being_cleared(cfg):
    start = datetime.now(UTC) - timedelta(minutes=5)
    enqueue(start.timestamp())
    generation = privacy_pending.stats(cfg)["generation"]
    privacy_pending.discard("synthetic")
    enqueue((start-timedelta(minutes=2)).timestamp(), "late")
    privacy_pending.discard("late")  # A concurrent drainer has persisted it.
    privacy_pending.finish_recovery(datetime.now(UTC), generation=generation)
    assert privacy_pending.stats(cfg)["recovery_floor"] == (start-timedelta(minutes=2)).timestamp()


def test_capture_index_obeys_half_open_windows_and_timezones(cfg):
    buf = paths.capture_buffer_dir()
    for name in ["2026-10-20T12-00-00p08-00.json", "2026-10-20T12-01-00p08-00.json",
                 "2026-10-20T04-00-30Z.json", "invalid.json"]:
        (buf/name).write_text("{}")
    index = aggregator.CaptureIndex()
    result = index.between(datetime(2026,10,20,4,0,tzinfo=UTC), datetime(2026,10,20,4,1,tzinfo=UTC))
    assert {p.name for p in result} == {"2026-10-20T12-00-00p08-00.json", "2026-10-20T04-00-30Z.json"}


def test_new_live_capture_does_not_starve_historical_recovery(cfg):
    now = datetime.now(UTC)
    enqueue((now-timedelta(days=1)).timestamp())
    generation = privacy_pending.stats(cfg)["generation"]
    privacy_pending.discard("synthetic")
    with privacy_pending._db() as conn, conn:
        privacy_pending._bump(conn, "generation", 1)
        conn.execute("INSERT INTO enqueues VALUES (?,?)", (generation+1, now.timestamp()))
    boundary = now - timedelta(minutes=1)
    privacy_pending.finish_recovery(boundary, generation=generation, complete=False)
    assert privacy_pending.stats(cfg)["recovery_floor"] == boundary.timestamp()


def test_health_notifies_once_for_unchanged_loss_and_tracks_recovery(cfg, monkeypatch):
    now = [10000.0]
    monkeypatch.setattr(pipeline_health.time, "time", lambda: now[0])
    monkeypatch.setattr(privacy_pending, "prune", lambda cfg: None)
    status = {"state": "blocked", "reason": "detector_unavailable", "pending":
              {"count": 1, "oldest_age_seconds": 300, "expired": 2, "expiring_within_6h": 1}}
    monkeypatch.setattr(content_privacy, "status", lambda cfg: status)
    events = []
    monkeypatch.setattr(pipeline_health, "record_model_failure", lambda **kw: events.append(kw) or True)
    first = pipeline_health.check_once(cfg)
    assert len(events) == 3
    assert {a["code"] for a in first["alerts"]} == {"privacy_unavailable", "records_lost", "queue_expiring"}
    now[0] += 60
    pipeline_health.check_once(cfg)
    assert len(events) == 3
    status["state"] = "ready"
    status["pending"]["expiring_within_6h"] = 0
    now[0] += 4000
    recovered = pipeline_health.check_once(cfg)
    assert recovered["outage_since"] is None and recovered["last_ready_at"] == now[0]
    assert len(events) == 3  # unchanged historical losses do not repeat
    assert (paths.runtime_dir()/"pipeline-health.json").stat().st_mode & 0o077 == 0


def test_empty_session_with_known_loss_writes_gap_without_inventing_activity(cfg, monkeypatch):
    start = datetime.now(UTC) - timedelta(hours=2)
    end = start + timedelta(minutes=5)
    with privacy_pending._db() as conn, conn:
        privacy_pending._record_loss(conn, "expired", start.timestamp(), end.timestamp(), 4)
    monkeypatch.setattr(content_privacy, "sanitize_payload", lambda payload, *a, **kw: payload)
    monkeypatch.setattr(session_reducer, "_call_reducer_llm", lambda *a, **kw: pytest.fail("LLM should not invent missing activity"))
    with fts.cursor() as conn:
        session_store.insert(conn, session_store.SessionRow(id="gap", start_time=start, end_time=end, status="ended"))
    result = session_reducer.reduce_session(cfg, session_id="gap", start_time=start, end_time=end)
    assert result.succeeded and result.written
    with fts.cursor() as conn:
        content = conn.execute("SELECT content FROM entries").fetchone()[0]
        assert "不能据此推断没有活动" in content


def test_historical_outage_warning_preserves_uncertain_gap_location(cfg):
    start = datetime.now(UTC) - timedelta(days=2)
    end = start + timedelta(hours=3)
    with privacy_pending._db() as conn, conn:
        conn.executemany("INSERT INTO state VALUES (?,?)", [("legacy_gap_start",start.timestamp()), ("legacy_gap_end",end.timestamp()), ("expired",2992)])
    assert "精确位置未知" in privacy_pending.loss_notice(start, end)
    assert privacy_pending.loss_notice(end+timedelta(seconds=1), end+timedelta(hours=1)) == ""
    assert privacy_pending.stats(cfg)["unlocated_losses"] == 2992
