import hashlib
import json

from openchronicle import cli
from openchronicle.capture import library, scheduler
from openchronicle.mcp import captures


def write(app, ts="2026-02-03T10:11:12+08:00"):
    return scheduler._write_capture({"timestamp": ts, "window_meta": {"app_name": app},
                                     "screenshot": {"image_base64": app}})


def hide(root, monkeypatch, path):
    monkeypatch.setattr(library, "RESERVE", 0)
    root.chmod(0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")
    library.mirror_batch(root, {path.stem: hashlib.sha256(path.read_bytes()).hexdigest()})
    path.rename(root / "save")
    library.object_path(root, path.stem).unlink()


def test_most_recent_instant_consistent_with_status(ac_root):
    a = write("A")
    b = write("B", "2026-02-03T05:00:00+00:00")
    assert cli._capture_buffer_status()["last_file"] == b.name
    c = write("C", "2026-02-03T05:00:00+00:00")
    (a.parent / "zzzz.json").write_text(json.dumps({"timestamp": "garbage"}))
    assert cli._capture_buffer_status()["last_file"] == c.name
    assert captures.read_recent_capture()["file_stem"] == c.stem


def test_missing_cold_first_does_not_hide_same_instant(ac_root, monkeypatch):
    first = write("A")
    second = write("B")
    hide(ac_root, monkeypatch, first)
    for app in ("B", None):
        hit = captures.read_recent_capture(at="2026-02-03T02:11:12Z", app_name=app)
        assert hit["file_stem"] == second.stem
    assert captures.read_recent_capture(file_stem=first.stem, app_name="B") is None
    hit = captures.read_recent_capture(file_stem=first.stem, include_screenshot=True)
    assert hit["availability"] == "archive_unavailable" and not hit["screenshot_available"]


def test_missing_cold_last_does_not_overwrite_same_instant(ac_root, monkeypatch):
    first = write("A")
    second = write("B")
    hide(ac_root, monkeypatch, second)
    hit = captures.read_recent_capture(at="2026-02-03T02:11:12Z", include_screenshot=True)
    assert hit["file_stem"] == first.stem and hit["screenshot_b64"] == "A"
    assert cli._capture_buffer_status()["app"] == "A"


def test_nearest_time_reads_one_body_without_enumerating_every_hit(ac_root, monkeypatch):
    selected = [write("A", f"2026-02-03T10:11:{i:02d}+08:00") for i in range(24)]
    loaded = []
    load = captures._load_capture

    def counted(p):
        loaded.append(p)
        return load(p)

    monkeypatch.setattr(captures, "_load_capture", counted)
    hit = captures.read_recent_capture(at="2026-02-03T10:11:14+08:00")
    assert hit["file_stem"] == selected[14].stem
    assert loaded == [selected[14]]


def test_large_folder_exact_spelling_check(ac_root, monkeypatch):
    import sys
    from pathlib import Path

    path = write("A")
    if sys.platform == "darwin":
        monkeypatch.setattr(Path, "iterdir", lambda *_: (_ for _ in ()).throw(AssertionError()))
    assert captures.read_recent_capture(file_stem=path.stem)["file_stem"] == path.stem
    assert captures.read_recent_capture(file_stem=path.stem.lower()) is None
