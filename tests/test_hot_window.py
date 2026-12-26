from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from openchronicle.capture import hot_window as hw


def _inventory():
    # Different wall-clock dates, exact boundary, collision, new arrival and a gap.
    ids = ["2026-02-02T23-59-59m05-00", "2026-02-03T13-00-00p08-00",
           "2026-02-03T13-00-00p08-00~" + "a"*64, "unknown",
           "2026-02-02T22-00-00m05-00", "2026-01-01T00-00-00Z"]
    now = datetime.fromisoformat("2026-02-10T05:00:00+00:00")
    items = {k: hw.Original("h", 10, 1) for k in ids}
    rows = {k: SimpleNamespace(row=("h", 10, 8, 1)) for k in ids[:-1]}
    rows[ids[4]].row = ("h", 10, 8, int(now.timestamp())*10**9)
    vault = SimpleNamespace(records=rows, revision="v", check=lambda: None)
    args = dict(indexed=set(ids) | {"missing"}, gaps={"missing"}, protected=set(), now=now)
    return ids, items, vault, args


def test_rolling_boundary_across_offsets_and_same_second():
    ids, items, vault, args = _inventory()
    p = hw.partition(vault, items, **args)
    assert p.cold == {ids[0]} and p.hot == set(ids[1:]) and p.gaps == {"missing"}
    assert hw.pilot(p, items, vault) == {}
    assert p.reasons == {"unknown_time": 1, "recent": 3, "not_in_set": 1}
    args["now"] += timedelta(seconds=1)
    args["protected"] = iter([ids[1]])
    assert hw.partition(vault, items, **args).cold == {ids[0], ids[2]}
    args["now"] += timedelta(days=30)
    args["protected"] = {ids[0]}
    p = hw.partition(vault, items, **args)
    assert set(hw.pilot(p, items, vault)) == {ids[1], ids[2], ids[4]}
    items[ids[4]] = replace(items[ids[4]], modified_ns=int(args["now"].timestamp())*10**9)
    assert ids[4] in hw.partition(vault, items, **args).hot


@pytest.mark.parametrize("fault", ["extra", "missing", "conflict", "unbound", "false_gap", "clock"])
def test_fail_closed(fault):
    ids, items, vault, args = _inventory()
    if fault == "missing":
        items.pop(ids[0])
    elif fault == "extra":
        args["indexed"].add("untracked")
    elif fault == "conflict":
        items[ids[0]] = replace(items[ids[0]], digest="different")
    elif fault == "unbound":
        args["protected"] = {"absent"}
    elif fault == "false_gap":
        args["gaps"].add(ids[0])
    else:
        args["now"] = datetime.now()
    with pytest.raises(ValueError):
        hw.partition(vault, items, **args)


def test_pilot_headroom():
    now = datetime.fromisoformat("2026-05-01T00:00:00+00:00")
    for size, count in [(10, 20), (3 << 20, 10), (33 << 20, 0)]:
        items = {f"2026-01-01T00-00-{n:02d}Z": hw.Original("h", size, 1) for n in range(30)}
        vault = SimpleNamespace(revision="v", check=lambda: None, records={
            k: SimpleNamespace(row=("h", size, 1, 1)) for k in items})
        p = hw.partition(vault, items, indexed=set(items), gaps=[], protected=[], now=now)
        assert len(hw.pilot(p, items, vault)) == count


def test_paused_shadow_never_completes(ac_root):
    ac_root.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    ids, items, vault, args = _inventory()
    stop = Event()
    stop.set()
    with pytest.raises(InterruptedError):
        hw.compare(vault, items, ids[:1], stop)
    with pytest.raises(ValueError):
        hw.compare(vault, items, [ids[0], ids[0]], stop)
