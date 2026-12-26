import hashlib
import os
from threading import Event

import pytest

from openchronicle.capture import library, offline, scheduler, wire
from openchronicle.capture.volumes import Volumes


@pytest.fixture
def recovery_set(ac_root, monkeypatch, tmp_path):
    monkeypatch.setattr(library, "RESERVE", 0)
    for path in (ac_root, tmp_path):
        path.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    primary = {"image_base64": "A" * 2048}
    data = {"timestamp": "2026-02-03T10:11:12+08:00", "visible_text": "example",
            "screenshots": [primary, {"image_base64": "B" * 2048}], "screenshot": primary}
    paths = [scheduler._write_capture(data),
             scheduler._write_capture({"timestamp": data["timestamp"], "visible_text": "other"}),
             scheduler._write_capture({"timestamp": "2026-02-02T23:59:00-05:00",
                                       "screenshot": primary})]
    values = {p.stem: p.read_bytes() for p in paths}
    assert library.mirror_batch(ac_root, {k: hashlib.sha256(v).hexdigest()
                                         for k, v in values.items()}) == 3
    key = os.urandom(32)
    medium = tmp_path / "sealed"
    return values, key, medium, offline.export_set(ac_root, medium, key)


def test_read_without_buffer_or_catalog(recovery_set, monkeypatch, tmp_path):
    values, key, folder, pin = recovery_set
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path / "absent"))
    archive = Volumes([(folder, pin)], key)
    assert archive.summary()["archived"] == 3
    assert any("~" in k for k in values)
    assert [archive.read(k) for k in reversed(values)] == list(reversed(values.values()))
    assert len(wire.decode(archive.read(next(iter(values))))["screenshots"]) == 2
    with pytest.raises(FileNotFoundError):
        archive.read("missing")
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("fault", ["empty", "wrong", "pin", "partial", "link", "duplicate",
                                  "tamper", "manifest", "trailing", "hardlink"])
def test_damage_fails_closed(recovery_set, fault):
    values, key, folder, pin = recovery_set
    src = [(folder, pin)]
    vault = Volumes(src, key)
    file = folder / "000000.ocv"
    before = file.read_bytes()
    if fault == "empty":
        key = None
    elif fault == "wrong":
        key = os.urandom(32)
    elif fault == "pin":
        src = [(folder, "0"*64)]
    elif fault == "duplicate":
        src *= 2
    elif fault == "partial":
        file.write_bytes(before[:-1])
    elif fault == "trailing":
        file.write_bytes(before + b"!")
    elif fault == "manifest":
        (folder / "volumes.oc").unlink()
    elif fault == "link":
        file.rename(folder / "other")
        file.symlink_to(folder / "other")
    elif fault == "hardlink":
        os.link(file, folder / "other")
    else:
        file.write_bytes(before[:-1] + bytes([before[-1] ^ 1]))
    with pytest.raises(library.Unavailable):
        Volumes(src, key)
    if fault not in ("empty", "wrong", "pin", "duplicate"):
        assert vault.summary()["missing_or_wrong_size"] == len(values)
        with pytest.raises(library.Unavailable):
            vault.read(next(iter(values)))


def test_interruption_and_frame_authentication(recovery_set, monkeypatch):
    values, key, folder, pin = recovery_set
    stop = Event()
    stop.set()
    with pytest.raises(InterruptedError):
        Volumes([(folder, pin)], key, stop=stop)
    vault = Volumes([(folder, pin)], key)
    from openchronicle.capture import transfer
    read = transfer._read
    monkeypatch.setattr(transfer, "_read", lambda f, n: read(f, n)[:-1] + b"!" + b"?")
    with pytest.raises(library.Unavailable):
        vault.read(next(iter(values)))


def test_pinned_generation_crash_rebuild_and_fast_open(ac_root, recovery_set, monkeypatch):
    from openchronicle.capture import volume_index as index
    values, key, folder, pin = recovery_set
    src = [(folder, pin)]
    vault = Volumes(src, key)
    with monkeypatch.context() as scope:
        def interrupt(*args):
            raise OSError("disk full")
        scope.setattr(library, "_publish", interrupt)
        with pytest.raises(OSError):
            index.publish(ac_root, vault)
    revision = index.publish(ac_root, vault)
    path = ac_root / ".volume-index" / revision
    inode = path.stat().st_ino
    assert all(k.encode() not in path.read_bytes() for k in values)
    assert key not in path.read_bytes()
    assert index.publish(ac_root, vault) == revision and path.stat().st_ino == inode
    with monkeypatch.context() as scope:
        scope.setattr(hashlib, "file_digest", lambda *_: pytest.fail("bulk rescan"))
        opened = index.reopen(ac_root, src, key, revision)
        assert {k: opened.read(k) for k in values} == values
        with pytest.raises(ValueError):
            index.publish(ac_root, opened)
    with pytest.raises(ValueError):
        index.reopen(ac_root, src, key, "../unsafe")
    with pytest.raises(library.Unavailable):
        index.reopen(ac_root, [(folder, "0"*64)], key, revision)
    path.write_bytes(b"not the approved generation")
    with pytest.raises(library.Unavailable):
        index.reopen(ac_root, src, key, revision)
    with pytest.raises(library.Unavailable):
        index.publish(ac_root, vault)
    path.rename(path.with_suffix(".retained"))
    assert index.publish(ac_root, Volumes(src, key)) == revision
    assert path.with_suffix(".retained").exists()
    (ac_root / ".pid").touch()
    with pytest.raises(ValueError):
        index.reopen(ac_root, src, key, revision)


def test_fast_open_authenticates_selected_frame(ac_root, recovery_set):
    from openchronicle.capture import volume_index as index
    values, key, folder, pin = recovery_set
    src = [(folder, pin)]
    vault = Volumes(src, key)
    revision = index.publish(ac_root, vault)
    part = folder / "000000.ocv"
    raw = part.read_bytes()
    part.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    reopened = index.reopen(ac_root, src, key, revision)
    last = max(reopened.records, key=lambda k: reopened.records[k].offset)
    with pytest.raises(library.Unavailable):
        reopened.read(last)
    with pytest.raises(library.Unavailable):
        Volumes(src, key)
    assert reopened.read(min(reopened.records)) == values[min(reopened.records)]


def _switch_copy(ac_root, monkeypatch):
    from openchronicle import paths

    root = ac_root.parent / "mixed"
    root.mkdir(mode=0o700)
    (root / ".offline-copy").write_bytes(b"isolated-v1\n")
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(root))
    paths.ensure_dirs()
    return root


def test_bound_mixed_consumers_and_recovery(recovery_set, ac_root, monkeypatch):
    import contextvars
    from datetime import datetime

    from openchronicle import cli
    from openchronicle.capture import capacity, catalog
    from openchronicle.mcp import captures
    from openchronicle.store import fts
    from openchronicle.timeline.aggregator import CaptureIndex

    values, key, folder, pin = recovery_set
    vault = Volumes([(folder, pin)], key)
    with pytest.raises(ValueError):
        with library.volume_view(ac_root, vault):
            pass
    root = _switch_copy(ac_root, monkeypatch)
    target = root.parent / "target"
    target.mkdir(mode=0o700)
    (target / ".offline-copy").write_bytes(b"isolated-v1\n")
    latest = scheduler._write_capture({"timestamp": "2026-02-04T00:01:00+08:00"})
    day = datetime.fromisoformat
    interval = [day("2026-02-02T00:00:00+00:00"), day("2026-02-03T23:00:00+00:00")]
    index = CaptureIndex()
    stem = next(iter(values))
    with library.volume_view(root, vault):
        inherited = contextvars.copy_context()
        with fts.cursor() as db:
            for k in values:
                catalog.backfill(db, catalog.locate(k))
        assert not catalog.locate(stem).exists()
        assert library.original(stem) == values[stem]
        assert {p.stem for p in index.between(*interval)} == set(values) | {latest.stem}
        assert captures.read_recent_capture()["file_stem"] == latest.stem
        r = captures.read_recent_capture(file_stem=stem, include_screenshot=True)
        assert r["source"] == "archive" and r["screenshots"][1]["image_base64"] == "B"*2048
        assert captures.search_captures(query="example")[0]["availability"] == "archived"
        assert captures.read_recent_capture(at="2026-02-03T10:11:12+08:00")["file_stem"] in values
        stats = cli._capture_buffer_status()
        assert stats["count"] == 4 and stats["hot"] == 1 and stats["index_only"] == 0
        assert capacity.inventory(Event())["archive"] == vault.summary()
        assert library.restore_batch(root, target, list(values)) == 3
        assert library.restore_batch(root, target, list(values)) == 0
        assert {p.stem: p.read_bytes() for p in (target / "capture-buffer").iterdir()} == values
        with pytest.raises(library.Unavailable):
            library.mirror_batch(root, {stem: "0"*64})
        with pytest.raises(ValueError):
            cli._clean_captures()
        (folder / "000000.ocv").rename(folder / "disconnected")
        missing = captures.read_recent_capture(file_stem=stem, include_screenshot=True)
        assert missing["availability"] == "archive_unavailable" and missing["source"] == "index"
        assert "screenshot_b64" not in missing and "screenshots" not in missing
        assert captures.read_recent_capture(file_stem=latest.stem)["file_stem"] == latest.stem
    assert library.reader() is None and not library.active()
    assert index.between(*interval) == [latest]
    with pytest.raises(library.Unavailable):
        inherited.run(library.reader)


def test_prohibit_implicit_activation_and_conflicts(recovery_set, ac_root, monkeypatch):
    from openchronicle.capture import catalog

    values, key, medium, pin = recovery_set
    vault = Volumes([(medium, pin)], key)
    root = _switch_copy(ac_root, monkeypatch)
    stem = next(iter(values))
    path = catalog.locate(stem)
    path.write_bytes(b"divergent")
    with library.volume_view(root, vault):
        with pytest.raises(ValueError, match="conflicting"):
            catalog.read(path)
        assert library.original(stem) == values[stem]
        with pytest.raises(ValueError):
            with library.volume_view(root, vault):
                pass
        (root / ".offline-copy").unlink()
        with pytest.raises(library.Unavailable):
            library.directory()
    assert not library.active()


def test_checkpoint_shadow_compares_real_bytes(recovery_set, ac_root):
    from openchronicle.capture import catalog, hot_window
    values, key, folder, pin = recovery_set
    vault = Volumes([(folder, pin)], key)
    parts = {k: hot_window.Original(hashlib.sha256(raw).hexdigest(), len(raw),
                                    catalog.locate(k).stat().st_mtime_ns) for k, raw in values.items()}
    assert hot_window.compare(vault, parts, values, Event()) == hot_window.compare(
        vault, parts, list(values), Event())
    p = catalog.locate(next(iter(parts)))
    s = p.stat()
    p.write_bytes(b"a"*s.st_size)
    os.utime(p, ns=(s.st_atime_ns, s.st_mtime_ns))
    with pytest.raises(ValueError, match="shadow mismatch"):
        hot_window.compare(vault, parts, values, Event())


def test_resumable_comparison_on_pressure_and_interruption(recovery_set, ac_root, monkeypatch):
    from openchronicle.capture import catalog, hot_window, shadow
    from types import SimpleNamespace
    values, key, folder, pin = recovery_set
    vault = Volumes([(folder, pin)], key)
    items = {k: hot_window.Original(hashlib.sha256(raw).hexdigest(), len(raw),
                                    catalog.locate(k).stat().st_mtime_ns) for k, raw in values.items()}
    monkeypatch.setattr(os, "getloadavg", lambda: (0,), raising=False)
    monkeypatch.setattr(library, "MAX_ITEMS", 1)
    monkeypatch.setattr(offline, "_INTERVAL", 0)
    monkeypatch.setattr(shadow.shutil, "disk_usage", lambda _: SimpleNamespace(free=120 << 30))
    stop = Event()

    def run(busy=False, daily=1, batches=None):
        return shadow.run(ac_root, vault, items, items, stop, daily_high=daily << 30,
                          staging=1 << 30, other=2 << 30, busy=lambda: busy,
                          max_batches=batches)

    assert run(busy=True)["state"] == "busy"
    assert run(daily=3)["state"] == "space"
    assert run(batches=1)["checked"] == 1
    stop.set()
    assert run()["remaining"] == 2
    stop.clear()
    with monkeypatch.context() as scope:
        def full(*args):
            raise OSError("full")
        scope.setattr(shadow.retention, "atomic", full)
        with pytest.raises(OSError):
            run()
    result = run()
    assert result["checked"] == 3 and result["newly_checked"] == 2
    assert run()["newly_checked"] == 0
    source = catalog.locate(next(iter(values)))
    source.write_bytes(b"broken")
    with pytest.raises(ValueError):
        run()


def test_mixed_restore_preserves_new_writes_and_both_versions(ac_root, monkeypatch, recovery_set):
    from types import SimpleNamespace
    from openchronicle.capture import layout_restore as lr

    values, key, folder, pin = recovery_set
    vault = Volumes([(folder, pin)], key)
    root = _switch_copy(ac_root, monkeypatch)
    extra = scheduler._write_capture({"timestamp": "2026-03-04T00:00:00Z", "visible_text": "new"})
    values[extra.stem] = extra.read_bytes()
    target = root.parent / "restored"
    target.mkdir(mode=0o700)
    (target / ".offline-copy").write_bytes(b"isolated-v1\n")
    buf = target / "capture-buffer"
    buf.mkdir()
    (buf / "increment.json").write_bytes(b"keep")
    (target / "index.db").write_bytes(b"current checkpoint")
    conflict = buf / (next(iter(values)) + ".json")
    conflict.write_bytes(b"another version")
    monkeypatch.setattr(lr.shutil, "disk_usage", lambda _: SimpleNamespace(free=135 << 30))
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in values.items()}
    with library.volume_view(root, vault):
        with pytest.raises(ValueError):
            lr.restore(root, root, hashes, daily_high=0, other=0)
        with pytest.raises(ValueError):
            lr.restore(root, target, hashes, daily_high=20 << 30, other=0)
        with monkeypatch.context() as scope:
            publish = library._publish
            def interrupt(path, data, modified):
                publish(path, data, modified)
                raise OSError("power interruption")
            scope.setattr(library, "_publish", interrupt)
            with pytest.raises(OSError):
                lr.restore(root, target, hashes, daily_high=0, other=0)
        assert lr.restore(root, target, hashes, daily_high=0, other=0) == lr.Result(3, 0, 1)
        assert lr.restore(root, target, hashes, daily_high=0, other=0) == lr.Result(0, 3, 1)
    saved, = (target / ".restore-conflicts").iterdir()
    assert saved.read_bytes() == values[conflict.stem]
    assert conflict.read_bytes() == b"another version"
    assert (buf / "increment.json").read_bytes() == b"keep"
    assert (buf / extra.name).read_bytes() == values[extra.stem]
    assert (target / "index.db").read_bytes() == b"current checkpoint"


def test_clone_may_not_replace_cold_read(ac_root, monkeypatch, recovery_set):
    from types import SimpleNamespace
    from openchronicle.capture import layout_restore as lr

    values, key, folder, pin = recovery_set
    vault = Volumes([(folder, pin)], key)
    root = _switch_copy(ac_root, monkeypatch)
    target = root.parent / "third"
    target.mkdir(mode=0o700)
    (target / ".offline-copy").write_bytes(b"isolated-v1\n")
    monkeypatch.setattr(lr.shutil, "disk_usage", lambda _: SimpleNamespace(free=135 << 30))
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in values.items()}
    with library.volume_view(root, vault):
        (folder / "000000.ocv").rename(folder / "offline")
        with pytest.raises(library.Unavailable):
            lr.restore(root, target, hashes, daily_high=0, other=0, retained=ac_root)
        assert not list((target / "capture-buffer").iterdir())


def test_encrypted_mcp_obeys_image_and_detection_policy(ac_root, recovery_set, monkeypatch):
    import asyncio

    from openchronicle import content_privacy, paths
    from openchronicle.config import CaptureConfig, Config
    from openchronicle.mcp import server

    values, key, folder, pin = recovery_set
    vault = Volumes([(folder, pin)], key)
    root = _switch_copy(ac_root, monkeypatch)
    stem = next(iter(values))
    request = dict(file_stem=stem, include_screenshot=True)
    with library.volume_view(root, vault):
        plain = server.build_server(Config())
        response = str(asyncio.run(plain.call_tool("read_recent_capture", request)))
        assert "example" in response and "B"*80 in response
        cfg = Config(capture=CaptureConfig(content_privacy_enabled=True))
        paths.config_file().write_text("[capture]\ncontent_privacy_enabled = true\n")

        def detect(data, timeout, cfg=None):
            text = data["text"]
            pos = text.find("example")
            spans = [] if pos < 0 else [dict(start=pos, end=pos+7, label="private_person")]
            return dict(ok=True, spans=spans, sha256=hashlib.sha256(text.encode()).hexdigest())

        monkeypatch.setattr(content_privacy, "_rpc", detect)
        client = server.build_server(cfg)
        filtered = str(asyncio.run(client.call_tool("read_recent_capture", request)))
        assert "images_omitted" in filtered and "filtered" in filtered and "archive" in filtered
        assert "example" not in filtered and "A"*80 not in filtered and "B"*80 not in filtered

        def offline(*args, **kwargs):
            raise content_privacy.PrivacyBlocked("blocked")

        monkeypatch.setattr(content_privacy, "_rpc", offline)
        failed = str(asyncio.run(client.call_tool("read_recent_capture", request)))
        assert "retryable" in failed and "example" not in failed and "B"*80 not in failed
