from datetime import datetime, timedelta

import pytest

from openchronicle import paths
from openchronicle.capture import scheduler
from openchronicle.config import Config
from openchronicle.store import fts
from openchronicle.timeline import aggregator, store, tick

START = datetime.fromisoformat("2026-02-03T10:11:00+08:00")
END = START + timedelta(minutes=1)


def write(offset=5):
    return scheduler._write_capture({"timestamp": (START + timedelta(seconds=offset)).isoformat(),
                                     "visible_text": "synthetic"})


def fixture(monkeypatch):
    monkeypatch.setattr(tick, "_now", lambda: END)
    monkeypatch.setattr(aggregator, "_timeline_entries", lambda *_: ["test"])
    cfg = Config()
    cfg.timeline.cold_lookback_minutes = 1
    return cfg


@pytest.mark.parametrize("fault", ["missing", "damaged", "changed"])
def test_partial_window_keeps_cursor(ac_root, monkeypatch, fault):
    cfg = fixture(monkeypatch)
    p = write()
    write(7)
    initial = p.read_bytes()
    if fault == "missing":
        p.unlink()
    elif fault == "changed":
        p.write_bytes(initial.replace(b"10:11:05", b"10:12:05"))
    else:
        p.write_bytes(b"{")
    with pytest.raises((ValueError, OSError)):
        tick._run_once(cfg)
    with fts.cursor() as db:
        assert store.get_scan_end(db) is None and not store.has_window(db, START, END)
    p.write_bytes(initial)
    assert tick._run_once(cfg) == 1
    assert tick._run_once(cfg) == 0
    with fts.cursor() as db:
        assert store.query_recent(db)[0].capture_count == 2
        assert store.get_scan_end(db) == END


def test_late_file_before_read_is_not_mistaken_for_empty(ac_root):
    index = aggregator.CaptureIndex()
    p = write()
    assert index.between(START, END) == [p]


def test_irrelevant_directory_is_not_a_capture(ac_root):
    (paths.capture_buffer_dir() / "bogus.json").mkdir()
    assert aggregator.CaptureIndex().between(START, END) == []
