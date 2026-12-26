from threading import Event

import pytest

from openchronicle.capture import observations as o


def test_inventory_never_reads_body_or_predicts_deletion(ac_root, monkeypatch):
    ac_root.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    data = ac_root / "capture-buffer" / "private-id.json"
    data.write_bytes(b"unparsed")
    stop = Event()
    a = o.sample(ac_root, stop)
    assert a[data.stem].size == 8
    monkeypatch.setattr(o, "_apfs_reader", lambda: lambda _: None)
    b = o.sample(ac_root, stop)
    report = o.changes({}, b, indexed={"a", "b", data.stem}, archived={"a"})
    assert report["archive_only"] == report["unmapped"] == report["added"] == 1
    assert "private-id" not in str(report)
    assert report["private_delta"] is None and list(report["daily_added_bytes"].values()) == [8]
    stop.set()
    with pytest.raises(InterruptedError):
        o.sample(ac_root, stop)
    stop.clear()
    (data.parent / "other.json").symlink_to(data)
    with pytest.raises(ValueError):
        o.sample(ac_root, stop)


def test_clone_growth_does_not_imply_new_capture():
    a = {"a": o.Item(9, 123, 0), "b": o.Item(20, 0, 4)}
    b = {"a": o.Item(9, 123, 9)}
    x = o.changes(a, b, indexed=set(), archived=None)
    assert x["removed"] == 1 and x["added"] == 0 and x["private_delta"] == 5
    assert x["unmapped"] is None and x["archive_only"] is None
    b["a"] = o.Item(10, 124, 9)
    assert o.changes(a, b, indexed=set(), archived=set())["changed_metadata"] == 1


@pytest.mark.parametrize("free,pause", [(118, True), (119, False)])
def test_peak_and_seven_day_reserve(free, pause):
    r = o.headroom(free=free*o.GIB, staging=2*o.GIB, daily_high=2*o.GIB, other=3*o.GIB)
    assert r["pause"] is pause and r["warning"]
    assert r["projected"][14] == (free-33)*o.GIB
    with pytest.raises(ValueError):
        o.headroom(free=free, staging=-1, daily_high=0, other=0)
