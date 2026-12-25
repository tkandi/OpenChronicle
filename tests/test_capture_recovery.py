import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from openchronicle import cli, paths
from openchronicle.capture import catalog, scheduler
from openchronicle.mcp import captures
from openchronicle.store import fts
from openchronicle.timeline.aggregator import captures_in_window

TS = "2026-02-03T10:11:12+08:00"


def sample(text="alpha", stamp=TS):
    return scheduler._write_capture({"timestamp": stamp, "visible_text": text,
                                     "window_meta": {"title": "fixture"}, "screenshot": {"image_base64": "sentinel"}})


def test_same_timestamp_different_body_and_deterministic_replay(ac_root):
    first = sample()
    second = sample("other")
    assert first != second and sample() == first and sample("other") == second
    t = datetime.fromisoformat(TS)
    assert set(captures_in_window(t, t + timedelta(seconds=2))) == {first, second}
    assert captures.read_recent_capture(file_stem=second.stem)["visible_text"] == "other"
    assert captures.read_recent_capture(file_stem=first.stem)["visible_text"] == "alpha"


def test_missing_exact_never_substitutes_a_nearby_screenshot(ac_root, monkeypatch):
    path = sample()
    path.unlink()
    sample("near", "2026-02-03T10:11:13+08:00")
    monkeypatch.setattr(cli, "_init", lambda: None)
    for _ in range(2):
        cli.rebuild_captures_index()
    hit, = captures.search_captures(query="alpha")
    assert hit["availability"] == "index_only"
    exact = captures.read_recent_capture(file_stem=hit["file_stem"], at=TS, include_screenshot=True)
    assert exact["source"] == "index" and exact["visible_text"] == "alpha"
    assert "sentinel" not in json.dumps(exact) and not exact["screenshot_available"]
    assert captures.read_recent_capture(file_stem=path.stem, app_name="other") is None
    assert captures.read_recent_capture(at=TS)["visible_text"] == "near"
    assert captures.read_recent_capture(file_stem="../invalid") is None
    assert sample("same time") != path
    assert not path.exists()


@pytest.mark.parametrize("committed", [False, True])
def test_retirement_recovery_after_restart(ac_root, committed):
    path = sample()
    with fts.cursor() as c:
        catalog.recover(c)
        c.execute("INSERT INTO capture_retirements VALUES(?,0)", (path.stem,))
        path.rename(catalog._hidden(path))
        if committed:
            c.execute("BEGIN")
            fts.delete_capture(c, path.stem)
            c.execute("UPDATE capture_retirements SET committed=1")
            c.commit()
    with fts.cursor() as reopened:
        for _ in range(2):
            catalog.recover(reopened)
            assert not catalog._hidden(path).exists()
            assert path.exists() == (not committed)
            assert bool(fts.search_captures(reopened, query="alpha")) == path.exists()


def test_index_error_restores_json_and_fts(ac_root, monkeypatch):
    path = sample()
    before = path.read_bytes()
    remove = fts.delete_capture

    def fail(conn, stem):
        remove(conn, stem)
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(fts, "delete_capture", fail)
    with pytest.raises(sqlite3.OperationalError):
        cli._clean_captures()
    assert path.read_bytes() == before
    assert captures.search_captures(query="alpha")[0]["availability"] == "file_present"


def test_malformed_and_wrong_timestamp_do_not_destroy_index(ac_root, monkeypatch):
    p = sample()
    monkeypatch.setattr(cli, "_init", lambda: None)
    for raw in ("{}", "[]", "{", '{"timestamp":"2026-02-01"}'):
        p.write_text(raw)
        cli.rebuild_captures_index()
        value = captures.read_recent_capture(file_stem=p.stem, include_screenshot=True)
        assert value["availability"] == "unverified" and value["visible_text"] == "alpha"


def test_bulk_explicit_clean_protected(ac_root):
    for i in range(120):
        (paths.capture_buffer_dir() / f"{i}.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        cli._clean_captures()
    assert len(list(paths.capture_buffer_dir().iterdir())) == 120


def test_index_unavailable_still_writes_recoverable_capture(ac_root, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(fts, "connect", lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError("busy")))
        p = sample()
    assert p.is_file()
    monkeypatch.setattr(cli, "_init", lambda: None)
    cli.rebuild_captures_index()
    assert captures.search_captures(query="alpha")[0]["file_stem"] == p.stem


def test_inventory_fingerprints_index_only_evidence(ac_root):
    ac_root.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    sample().unlink()
    for _ in range(2):
        assert catalog.inventory(ac_root)["index_only"] == 1
    with fts.cursor() as c:
        c.execute("UPDATE captures SET visible_text='changed'")
    with pytest.raises(ValueError):
        catalog.inventory(ac_root)


def test_counts_distinguish_index_only_and_file_only_without_hydration(ac_root, monkeypatch):
    from pathlib import Path
    missing = sample()
    missing.unlink()
    present = sample("new", "2026-02-03T10:11:13+08:00")
    (paths.capture_buffer_dir() / "0.json").write_text("{}")
    read = Path.read_bytes
    opened = []
    def watched(path):
        if path.suffix == ".json":
            opened.append(path)
        return read(path)
    monkeypatch.setattr(Path, "read_bytes", watched)
    info = cli._capture_buffer_status()
    assert info["count"] == info["indexed"] == 2
    assert info["index_only"] == info["unindexed"] == 1
    assert opened == [present]
    present.unlink()
    (paths.capture_buffer_dir() / "0.json").unlink()
    assert cli._capture_buffer_status()["index_only"] == 2


def test_stripped_and_unavailable_images_never_hydrated_from_other_sources(ac_root):
    path = sample()
    assert captures.read_recent_capture(file_stem=path.stem)["screenshot_available"]
    data = json.loads(path.read_text())
    data["screenshot_stripped"] = True
    path.write_text(json.dumps(data))
    for lookup in (dict(file_stem=path.stem), dict(at=TS)):
        hit = captures.read_recent_capture(include_screenshot=True, **lookup)
        assert hit["availability"] == "stripped" and not hit["screenshot_available"]
        assert hit["source"] == "buffer" and "sentinel" not in json.dumps(hit)
    shadow = ac_root / ".review-archive/files"
    shadow.mkdir(parents=True)
    path.rename(shadow / path.name)
    exact = captures.read_recent_capture(file_stem=path.stem, include_screenshot=True)
    assert exact["source"] == "index" and exact["availability"] == "index_only"
    assert not exact["screenshot_available"]
    assert captures.read_recent_capture(at=TS) is None
