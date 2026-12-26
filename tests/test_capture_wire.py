import base64
import json
import os

import pytest

from openchronicle.capture import catalog, scheduler
from openchronicle.mcp import captures


def fixture():
    images = [{"image_base64": base64.b64encode(os.urandom(8000)).decode(), "monitor": {"index": i}}
              for i in range(2)]
    return {"timestamp": "2026-02-03T10:11:12+08:00", "visible_text": "测试",
            "screenshots": images, "screenshot": images[0]}


def test_store_one_copy_of_each_display(ac_root):
    data = fixture()
    before = json.dumps(data, ensure_ascii=False).encode()
    path = scheduler._write_capture(data)
    raw = path.read_bytes()
    assert raw.count(data["screenshot"]["image_base64"].encode()) == 1
    assert catalog.read(path) == data
    assert scheduler._write_capture(data) == path
    hit = captures.read_recent_capture(file_stem=path.stem, include_screenshot=True)
    assert [s["image_base64"] for s in hit["screenshots"]] == [s["image_base64"] for s in data["screenshots"]]
    assert hit["screenshot_b64"] == data["screenshot"]["image_base64"]
    from openchronicle.capture import wire
    assert wire.legacy(raw) == before
    assert len(raw) < .70 * len(before)
    path.write_bytes(raw.replace(b"image_base64", b"image_base42"))
    with pytest.raises(ValueError):
        catalog.read(path)


def test_failed_persistence_does_not_consume_fingerprint(ac_root, monkeypatch):
    data = fixture()
    runner = scheduler._CaptureRunner(None, None)
    monkeypatch.setattr(runner, "_replay_pending", lambda: None)
    monkeypatch.setattr(scheduler, "_build_capture", lambda *a, **k: data)
    write = scheduler._write_capture
    calls = []

    def flaky(out):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk full")
        return write(out)

    monkeypatch.setattr(scheduler, "_write_capture", flaky)
    for _ in range(3):
        runner.run(None)
    assert len(calls) == 2
    assert len(list((ac_root / "capture-buffer").glob("*.json"))) == 1


def test_nonaliased_records_preserve_exact_legacy_layout():
    from openchronicle.capture import wire
    data = fixture()
    data["screenshot"] = dict(data["screenshot"], extra=True)
    raw = json.dumps(data, ensure_ascii=False).encode()
    assert wire.encode(data) == wire.legacy(raw) == raw
    assert wire.decode(raw) == data
    assert wire.legacy(b'{"a": 0,"a": 1}\n') == b'{"a": 0,"a": 1}\n'


def test_publish_refuses_racing_destination(tmp_path):
    src = tmp_path / "ready"
    dest = tmp_path / "new"
    src.write_bytes(b"source")
    dest.write_bytes(b"newer")
    with pytest.raises(FileExistsError):
        catalog.publish_new(src, dest)
    assert src.read_bytes() == b"source" and dest.read_bytes() == b"newer"
    published = tmp_path / "free"
    catalog.publish_new(src, published)
    assert not src.exists()
    assert published.stat().st_nlink == 1 and published.read_bytes() == b"source"


def test_failure_at_publish_keeps_old_file_and_allows_retry(ac_root, monkeypatch):
    data = fixture()

    def fail(*args):
        raise OSError("injected")

    with monkeypatch.context() as fault:
        fault.setattr(catalog, "publish_new", fail)
        with pytest.raises(OSError):
            scheduler._write_capture(data)
    assert not list((ac_root / "capture-buffer").iterdir())
    assert catalog.read(scheduler._write_capture(data)) == data
