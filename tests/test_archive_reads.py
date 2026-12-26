import hashlib
import json

import pytest

from openchronicle import cli
from openchronicle.capture import catalog, library, scheduler
from openchronicle.mcp import captures
from openchronicle.store import fts

TS = "2026-02-03T10:11:12+08:00"


def capture(text="alpha", at=TS):
    image = {"image_base64": text * 100}
    return {"timestamp": at, "visible_text": text, "screenshot": image,
            "screenshots": [image, {"image_base64": "secondary"}]}


@pytest.fixture
def cold(ac_root, monkeypatch):
    monkeypatch.setattr(library, "RESERVE", 0)
    ac_root.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    p = scheduler._write_capture(capture())
    h = hashlib.sha256(p.read_bytes()).hexdigest()
    library.mirror_batch(ac_root, {p.stem: h})
    p.rename(ac_root / "isolated-original")
    return p


def test_archived_fts_and_precise_reads(cold, monkeypatch):
    latest = scheduler._write_capture(capture("newer", "2026-02-03T05:00:00+00:00"))
    assert captures.read_recent_capture()["file_stem"] == latest.stem
    read = captures.read_recent_capture(file_stem=cold.stem, include_screenshot=True)
    assert read["source"] == "archive" and read["screenshot_b64"] == "alpha" * 100
    assert len(read["screenshots"]) == 2
    assert captures.read_recent_capture(at=TS)["file_stem"] == cold.stem
    assert captures.search_captures(query="alpha")[0]["availability"] == "archived"
    status = cli._capture_buffer_status()
    assert status["count"] == 2 and status["hot"] == status["archived"] == 1
    assert status["index_only"] == 0
    monkeypatch.setattr(cli, "_init", lambda: None)
    cli.rebuild_captures_index()
    assert catalog.read(cold) == capture()
    assert scheduler._write_capture(capture()) == cold
    assert not cold.exists()
    other = scheduler._write_capture(capture("different"))
    assert other.stem.startswith(cold.stem + "~")
    assert captures.read_recent_capture(file_stem=cold.stem)["visible_text"] == "alpha"
    with pytest.raises(ValueError):
        cli._clean_captures()


def test_offline_corrupt_archive_keeps_text_only(cold, ac_root):
    scheduler._write_capture(capture("near", "2026-02-03T10:11:13+08:00"))
    obj = library.object_path(ac_root, cold.stem)
    obj.write_bytes(b"bad")
    for _ in range(2):
        hit = captures.read_recent_capture(file_stem=cold.stem, include_screenshot=True)
        assert hit["availability"] == "archive_unavailable"
        assert hit["source"] == "index" and hit["visible_text"] == "alpha"
        assert not hit["screenshot_available"] and "secondary" not in json.dumps(hit)
        if obj.exists():
            obj.unlink()
    assert captures.search_captures(query="alpha")[0]["availability"] == "archive_unavailable"
    assert cli._capture_buffer_status()["index_only"] == 0


def test_ambiguous_hot_copy_never_wins(cold):
    cold.write_text(json.dumps(capture("unrelated")))
    assert captures.read_recent_capture(file_stem=cold.stem)["availability"] == "unverified"
    with fts.cursor() as db:
        with pytest.raises(ValueError):
            catalog.backfill(db, cold)
    assert captures.read_recent_capture(at=TS)["availability"] == "unverified"


def test_archived_timeline_and_outage(cold, ac_root):
    from datetime import datetime, timedelta

    from openchronicle.timeline import aggregator

    start = datetime.fromisoformat(TS)
    with fts.cursor() as db:
        paths = aggregator.CaptureIndex(db).between(start, start + timedelta(minutes=1))
    assert paths == [cold]
    assert aggregator._load_captures(paths)[0][1] == capture()
    library.object_path(ac_root, cold.stem).unlink()
    with pytest.raises(ValueError):
        aggregator._load_captures(paths)
