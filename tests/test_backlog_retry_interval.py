"""The same backlog pacing rule applies on disk, in the editor and at runtime."""

import json
import tomllib
from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from openchronicle import cli, config, config_editor as editor
from openchronicle.session import tick
from openchronicle.store import fts
from openchronicle.timeline.store import set_scan_end

KEY = "backlog_retry_interval_minutes"
FIELD = "session." + KEY
MARKER = "synthetic-private-field"


@pytest.mark.parametrize("raw", ['"30"', f'"{MARKER}"', "false", "true", "-1", "1.0", "nan",
                                 "inf", "[]", f'{{ secret = "{MARKER}" }}', "2025-12-01"])
def test_invalid_interval_rejected_before_writes(ac_root, raw):
    text = f"[session]\n{KEY} = {raw}\n"
    path = ac_root / "config.toml"
    path.write_text(text)
    mapping = tomllib.loads(text)
    cfg = config.Config()
    cfg.session.backlog_retry_interval_minutes = mapping["session"][KEY]
    before = set(ac_root.rglob("*"))
    for action in (
        lambda: config.from_mapping(mapping), lambda: config.load(path),
        lambda: config.SessionConfig(**mapping["session"]),
        lambda: tick._defer_backlog_retry(cfg, 0),
    ):
        with pytest.raises(ValueError, match=FIELD) as exc:
            action()
        assert MARKER not in str(exc.value)
    for action in (
        lambda: editor.validate_mapping(mapping), lambda: editor.validate_text(text),
        lambda: editor.patch_text("", {FIELD: mapping["session"][KEY]}),
        lambda: editor.write_text_atomic(path, text, expected_sha256=None),
        lambda: editor.apply_updates(path, {"session.flush_minutes": 7}, expected_sha256=None),
    ):
        with pytest.raises(editor.ConfigEditorError, match=FIELD) as exc:
            action()
        assert MARKER not in str(exc.value)
    view = editor.snapshot_payload(path)
    assert not view["valid"] and FIELD in view["error"] and MARKER not in json.dumps(view)
    assert path.read_text() == text and set(ac_root.rglob("*")) == before


@pytest.mark.parametrize("mode", ["--validate-json", "--write-json", "--patch-json"])
@pytest.mark.parametrize("exists", [False, True])
def test_invalid_cli_request_has_no_side_effects(ac_root, mode, exists):
    path = ac_root / "config.toml"
    if exists:
        path.write_text("[session]\ngap_minutes = 7\n")
    before = {p: p.read_bytes() if p.is_file() else None for p in ac_root.rglob("*")}
    payload = ({"updates": {FIELD: {"nested": MARKER}}} if mode == "--patch-json"
               else {"content": f'[session]\n{KEY} = "{MARKER}"\n'})
    result = CliRunner().invoke(cli.app, ["config", mode], input=json.dumps(payload))
    assert result.exit_code == 2 and MARKER not in result.output
    assert FIELD in json.loads(result.output)["error"]
    assert before == {p: p.read_bytes() if p.is_file() else None for p in ac_root.rglob("*")}


def test_patch_interval_preserves_unrelated_settings_and_zero(ac_root):
    path = ac_root / "config.toml"
    source = """[session]
backlog_retry_interval_minutes = 30 # pacing
future_key = "retained"
[capture]
content_privacy_retention_hours = 168
[models.default]
max_input_tokens = 16000
[future.nested]
value = [1, 3]
"""
    path.write_text(source)
    assert config.SessionConfig().backlog_retry_interval_minutes == 0
    for minutes in [0, 1, 30]:
        previous = path.read_text()
        snapshot = editor.snapshot_payload(path)
        result = CliRunner().invoke(cli.app, ["config", "--patch-json"], input=json.dumps(
            {"expected_sha256": snapshot["sha256"], "updates": {FIELD: minutes}}
        ))
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["changed"]
        expected = tomllib.loads(source)
        expected["session"][KEY] = minutes
        assert tomllib.loads(path.read_text()) == expected and "# pacing" in path.read_text()
        assert editor.snapshot_payload(path)["values"]["session"][KEY] == minutes
        assert config.load(path).session.backlog_retry_interval_minutes == minutes
        with pytest.raises(editor.ConfigConflictError):
            editor.apply_updates(path, {FIELD: 7}, expected_sha256=editor.sha256_text(previous))


def test_exact_retry_and_backlog_boundaries(ac_root, monkeypatch):
    now = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(tick, "datetime", Clock)
    cfg = config.from_mapping({"models": {"default": {"llama_cpp": True}}})
    assert not tick._defer_backlog_retry(cfg, 0)
    cfg.session.backlog_retry_interval_minutes = 30
    assert not tick._defer_backlog_retry(cfg, 0)
    with fts.cursor() as db:
        set_scan_end(db, now - timedelta(minutes=30))
        assert not tick._defer_backlog_retry(cfg, 0)
    now += timedelta(seconds=1)
    assert tick._defer_backlog_retry(cfg, 1799.99)
    assert not tick._defer_backlog_retry(cfg, 1800)
    cfg.session.backlog_retry_interval_minutes = 0
    assert not tick._defer_backlog_retry(cfg, 0)
    cfg.session.backlog_retry_interval_minutes = 30
    cfg.model_for("timeline").llama_cpp = False
    assert not tick._defer_backlog_retry(cfg, 0)


def test_runtime_cli_rejects_bad_disk_config_before_initialization(ac_root, monkeypatch):
    root = ac_root / "fresh"
    root.mkdir()
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(root))
    path = root / "config.toml"
    text = f'[session]\n{KEY} = "{MARKER}"\n'
    path.write_text(text)
    result = CliRunner().invoke(cli.app, ["status", "--no-model-checks"])
    assert result.exit_code == 2
    assert FIELD in result.output and MARKER not in result.output
    assert list(root.iterdir()) == [path] and path.read_text() == text
