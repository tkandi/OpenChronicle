from dataclasses import replace

import pytest

from openchronicle.capture import rollout_review as r

START = 1_700_000_000
BASE = r.Window(START, 10, 5, 80, 100, 130*r.GIB, True, True, True)


def series(days):
    return [replace(BASE, end=START+(i+1)*r.WINDOW) for i in range(int(days*r.DAY/r.WINDOW))]


def evaluate(frames, later=0):
    return r.review(frames, start=START, now=frames[-1].end+later, capture_ms=10, search_ms=5)


@pytest.mark.parametrize("days,day,shadow,fortnight", [
    (0.5, False, False, False), (1, True, False, False), (3, True, True, False),
    (13, True, True, False), (14, True, True, True)])
def test_clock_thresholds(days, day, shadow, fortnight):
    result = evaluate(series(days))
    assert (result.day, result.shadow, result.fortnight) == (day, shadow, fortnight)


@pytest.mark.parametrize("change,reason", [
    (dict(cold_ms=101), "cold_latency"), (dict(search_ms=float("nan")), "insufficient"),
    (dict(min_samples=29), "insufficient"), (dict(free=99*r.GIB), "space"),
    (dict(available=False), "unavailable"), (dict(equivalent=False), "unsafe"),
    (dict(protected=False), "unsafe"), (dict(end=START), "discontinuous")])
def test_hard_stop(change, reason):
    frames = series(3)
    frames[90] = replace(frames[90], **change)
    report = evaluate(frames)
    assert not report.shadow and reason in report.reasons


@pytest.mark.parametrize("metric", ["capture_ms", "search_ms"])
def test_lag_requires_consecutive_samples(metric):
    frames = series(3)
    frames[-1] = replace(frames[-1], **{metric: 12})
    assert evaluate(frames).shadow
    assert "stale" in evaluate(frames, r.WINDOW).reasons
    frames[-2] = replace(frames[-2], **{metric: 12})
    assert "latency" in evaluate(frames).reasons
    frames.pop(100)
    assert "discontinuous" in evaluate(frames).reasons


def test_exit_is_always_dry_and_requires_real_gain():
    same_disk = r.exit_review(evaluate(series(3)), restores=["a", "a "], independent=False,
                              measured_net=-100, unique=None, unresolved=True)
    assert not same_disk["may_remove"]
    assert set(same_disk["reasons"]) == {"second_restore", "rollback_period", "independent_copy",
                                        "protected_evidence", "no_positive_measurement",
                                        "separate_authorization"}
    ready = r.exit_review(evaluate(series(14)), restores=["a", "b"], independent=True,
                          measured_net=1, unique=False, unresolved=False)
    assert ready == dict(dry_run=True, may_remove=False, reasons=["separate_authorization"])
