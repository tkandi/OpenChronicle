"""Health snapshots may lag live status and must never outlive their producer."""

import json
import os
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from openchronicle import cli, config, content_privacy, paths, pipeline_health as health
from openchronicle import privacy_console, privacy_pending

MESSAGE = "synthetic outage"
ALERT = {"code": "privacy_unavailable", "message": MESSAGE}


@pytest.fixture
def runtime(ac_root, monkeypatch):
    clock = [1_800_000_000.0]
    # Patch only the health code, not asyncio deadlines or the filesystem.
    fake = SimpleNamespace(time=lambda: clock[0])
    monkeypatch.setattr(health, "time", fake)
    monkeypatch.setattr(content_privacy, "time", fake)
    monkeypatch.setattr(content_privacy, "_rpc", lambda *a, **kw: {"ok": True})
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled = true\n")
    return clock, config.load()


def snapshot(t, **fields):
    path = paths.runtime_dir() / "pipeline-health.json"
    data = {"time": t, "state": "blocked", "alerts": [ALERT], "pending_count": 4}
    path.write_text(json.dumps({**data, **fields}))
    return path


def status(machine=True):
    args = ["status", "--no-model-checks"] + (["--json"] if machine else [])
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    return json.loads(result.output) if machine else result.output


@pytest.mark.parametrize(("age", "valid"), [(-0.01, False), (0, True), (179.99, True),
                                            (180, False), (181, False), (3600, False)])
def test_snapshot_age(runtime, age, valid):
    clock, cfg = runtime
    snapshot(clock[0] - age)
    assert bool(health.read()) is valid
    assert bool(privacy_console.pipeline_status(cfg)["health"]) is valid


@pytest.mark.parametrize("fields", [
    {"time": None}, {"time": True}, {"time": "1800000000"}, {"time": float("nan")},
    {"time": float("inf")}, {"pending_count": -1}, {"pending_count": True},
    {"pending_count": None}, {"alerts": None},
    {"state": "unknown"}, {"state": []}, {"alerts": [None]}, {"alerts": "corrupt"},
    {"alerts": [{"code": "privacy_unavailable"}]},
])
def test_malformed_snapshot_is_not_an_alarm(runtime, fields):
    clock, _ = runtime
    snapshot(clock[0], **fields)
    assert health.read() == {}
    assert MESSAGE not in status(False)


@pytest.mark.parametrize("payload", ["", "null", "{}", "[]", "[", " " * 32000])
def test_missing_and_invalid_snapshot(runtime, payload):
    assert not health.read()
    (paths.runtime_dir() / "pipeline-health.json").write_text(payload)
    assert not health.read()


def test_live_recovery_overrides_earlier_alerts(runtime, monkeypatch):
    clock, cfg = runtime
    snapshot(clock[0])
    assert status()["content_privacy"]["state"] == "ready"
    assert not status()["pipeline_health"].get("alerts")
    assert MESSAGE not in status(False)

    def blocked(*a, **kw):
        raise content_privacy.PrivacyBlocked("detector_busy")

    monkeypatch.setattr(content_privacy, "_rpc", blocked)
    assert status()["pipeline_health"]["alerts"] == [ALERT]
    assert MESSAGE in status(False)
    clock[0] += 180
    report = status()
    assert report["content_privacy"]["state"] == "blocked"
    assert not report["pipeline_health"].get("alerts")
    assert MESSAGE not in status(False)
    assert not privacy_console.pipeline_status(cfg)["health"]


def test_disabled_does_not_report_recovery_or_drop_historical_counts(runtime):
    clock, _ = runtime
    with privacy_pending._db() as db, db:
        db.execute("INSERT INTO pending VALUES (?,?,?)", ("sample", clock[0], b"fixture"))
        db.execute("INSERT INTO state VALUES ('expired',3)")
    snapshot(clock[0])
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled = false\n")
    cfg = config.load()
    report = status()
    assert report["content_privacy"]["state"] == "disabled"
    assert report["pipeline_health"]["state"] == "disabled"
    assert report["pipeline_health"]["alerts"] == []
    assert "recovering" not in report["health"]["label"]
    text = status(False)
    assert "disabled" in text and "recovering" not in text
    assert MESSAGE not in text and "3 expired" in text and "1 pending" in text
    view = privacy_console.pipeline_status(cfg)
    assert view["health"]["state"] == "disabled" and view["capture_queue"]["count"] == 1
    assert health.check_once(cfg)["state"] == "disabled"
    assert json.loads((paths.runtime_dir() / "pipeline-health.json").read_text())["state"] == "disabled"
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled = true\n")
    assert not health.read()
    assert privacy_pending.stats(config.load())["count"] == 1


def test_disabled_check_does_not_create_queue(ac_root):
    cfg = config.Config()
    assert not content_privacy.status(cfg)["enabled"]
    assert health.check_once(cfg)["state"] == "disabled"
    assert not (ac_root / "private/content-privacy/pending.sqlite3").exists()


@pytest.mark.parametrize(("age", "state"), [(0, "blocked"), (179.5, "blocked"),
                                             (180, "ready"), (201, "ready"), (-1, "ready")])
def test_detector_cache_uses_same_boundary(runtime, age, state):
    clock, cfg = runtime
    cache = paths.runtime_dir() / "content-privacy-status.json"
    cache.write_text(json.dumps({"time": clock[0] - age, "state": "inspection_timeout"}))
    assert content_privacy.status(cfg)["state"] == state
    for bad in ([], {"time": clock[0]}, {"state": "garbage", "time": clock[0]}):
        cache.write_text(json.dumps(bad))
        assert content_privacy.status(cfg)["state"] == "ready"


@pytest.mark.parametrize("marker", ["config.toml", ".pid"])
def test_previous_configuration_or_daemon_cannot_supply_current_status(runtime, marker):
    clock, cfg = runtime
    path = snapshot(clock[0])
    cache = paths.runtime_dir() / "content-privacy-status.json"
    cache.write_text(json.dumps({"time": clock[0], "state": "inspection_failed"}))
    newer = paths.root() / marker
    if not newer.exists():
        newer.write_text("9999999")
    for file in (path, cache):
        os.utime(file, (newer.stat().st_mtime - 2,) * 2)
    assert not health.read()
    assert content_privacy.status(cfg)["state"] == "ready"


def test_stale_outage_cannot_backdate_new_failure_or_repeat_loss(runtime, monkeypatch):
    clock, cfg = runtime
    events = []
    current = {"state": "blocked", "pending": {"count": 0, "expired": 2}}
    monkeypatch.setattr(health, "record_model_failure", lambda **kw: events.append(kw) or True)
    monkeypatch.setattr(content_privacy, "status", lambda cfg: current)
    snapshot(clock[0] - 3600, outage_since=clock[0] - 4000,
             notified={"records_lost": {"time": clock[0] - 3700, "count": 2}})
    first = health.check_once(cfg)
    assert first["outage_since"] == clock[0] and not events
    clock[0] += 120
    assert "privacy_unavailable" in {a["code"] for a in health.check_once(cfg)["alerts"]}
    assert len(events) == 1
    current["state"] = "ready"
    assert health.check_once(cfg)["outage_since"] is None
    cfg.capture.content_privacy_enabled = False
    health.check_once(cfg)
    cfg.capture.content_privacy_enabled = True
    clock[0] += 3700
    health.check_once(cfg)
    assert len(events) == 1
    current["pending"]["expired"] += 1
    health.check_once(cfg)
    assert len(events) == 2


def test_malformed_notification_metadata_does_not_break_writer(runtime, monkeypatch):
    clock, cfg = runtime
    monkeypatch.setattr(health, "record_model_failure", lambda **kw: True)
    monkeypatch.setattr(content_privacy, "status", lambda cfg: {"state": "blocked", "pending": {"expired": 1}})
    snapshot(clock[0], notified={"records_lost": ["bad"]}, outage_since="bad")
    assert health.check_once(cfg)["outage_since"] == clock[0]


def test_notifier_observes_published_snapshot_before_dispatch(runtime, monkeypatch):
    clock, cfg = runtime
    blocked = {"state": "blocked", "pending": {"count": 1, "oldest_age_seconds": 180}}
    monkeypatch.setattr(content_privacy, "status", lambda c: blocked)
    calls = []

    def notify(**kw):
        current = health.read(cfg)
        assert any(a["message"] == str(kw["error"]) for a in current["alerts"])
        calls.append(kw["stage"])
        return True

    monkeypatch.setattr(health, "record_model_failure", notify)
    health.check_once(cfg)
    assert calls == ["privacy"]
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled = false\n")
    clock[0] += 60
    assert health.check_once(cfg)["state"] == "disabled"
    assert calls == ["privacy"]


def test_invalid_history_is_unknown_not_zero(runtime):
    _, cfg = runtime
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled = false\n")
    path = paths.root() / "private/content-privacy/pending.sqlite3"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b"invalid")
    assert status()["content_privacy"]["pending"]["unavailable"]
    assert "History unavailable" in status(False)
    assert path.read_bytes() == b"invalid"


def test_old_config_revision_cannot_be_revived_by_rewriting_the_file(runtime):
    clock, cfg = runtime
    stamp = paths.config_file().stat().st_mtime_ns
    snapshot(clock[0], config_mtime_ns=stamp - 1)
    assert not health.read(cfg)
    snapshot(clock[0], config_mtime_ns=stamp)
    assert health.read(cfg)["state"] == "blocked"
