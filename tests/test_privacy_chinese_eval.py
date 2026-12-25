import importlib.util
from collections import Counter
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("chinese_eval", Path(__file__).parents[1]/"scripts/privacy-chinese-eval.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


def test_frozen_synthetic_corpus_annotations_are_valid_and_cover_each_group():
    cases = evaluation.corpus()
    assert len(cases) == len({case["id"] for case in cases}) == 360
    groups = Counter(case["group"] for case in cases)
    assert groups["negative"] == 80 and groups["policy_gap"] == 20
    for case in cases:
        scored = evaluation.score(case, case["spans"])
        assert scored["missed_characters"] == scored["extra_masked_characters"] == 0
        assert bool(case["spans"]) == (case["group"] not in {"negative", "policy_gap"})


def test_character_metrics_count_partial_leaks_and_false_positives():
    case = evaluation.marked("synthetic", "person", "姓名：【private_person|林知夏】；公开词句。")
    scored = evaluation.score(case, [(3, 5, "private_person"), (7, 11, "private_person")])
    assert scored["sensitive_characters"] == 3 and scored["missed_characters"] == 1
    assert scored["extra_masked_characters"] == 4 and not scored["fully_covered"]
    with pytest.raises(ValueError, match="invalid_span"):
        evaluation.score(case, [(0, 100, "private_person")])


def test_bio_decoder_recovers_window_start_inside_entity_and_single_tags():
    decoded = evaluation.decode_bio([(0, 1), (1, 2), (2, 3), (3, 4), (4, 5)],
                                    [1, 2, 0, 3, 0], {0: "O", 1: "I-name", 2: "E-name", 3: "S-mobile"})
    assert decoded == [(0, 2, "private_person"), (3, 4, "private_phone")]


def test_failures_and_policy_gaps_cannot_count_as_success_or_recall():
    row = evaluation.score(evaluation.marked("a", "person", "【private_person|林知夏】"), [(0, 3, "private_person")])
    rows = [{**row, "id": "a", "group": "person", "seconds": .1, "cache_hit": False},
            {"id": "b", "group": "person", "error": "RuntimeError", "seconds": .2},
            {"id": "c", "group": "policy_gap", "seconds": .3, "cache_hit": False}]
    summary = evaluation.summarize(rows)
    assert summary["completed"] == summary["errors"] == summary["positive_cases"] == 1
    assert summary["uncached_p95_seconds"] == .1


def test_contention_is_retried_but_never_scored_as_detection(monkeypatch):
    monkeypatch.setattr(evaluation.time, "sleep", lambda _: None)
    calls = []
    def detector(text):
        calls.append(text)
        if len(calls) < 3:
            raise RuntimeError("detector_busy")
        return [(0, 3, "private_person")], False
    spans, cached, retries = evaluation.inspect_with_retry(detector, "合成名")
    assert spans == [(0, 3, "private_person")] and not cached and retries == 2


def test_permanent_failures_are_not_retried_or_hidden(monkeypatch):
    monkeypatch.setattr(evaluation.time, "sleep", lambda _: pytest.fail("No retry for corrupted results"))
    def failed(_):
        raise RuntimeError("inspection_failed")
    with pytest.raises(RuntimeError, match="inspection_failed"):
        evaluation.inspect_with_retry(failed, "合成名")
