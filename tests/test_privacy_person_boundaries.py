from __future__ import annotations

import hashlib
from datetime import datetime

import pytest

from openchronicle import content_privacy as privacy
from openchronicle import privacy_boundaries, privacy_pending
from openchronicle import privacy_scope as scope
from openchronicle.config import CaptureConfig, Config
from openchronicle.store import files

NAME = "合成王海宁"
UNKNOWN = "合成未知联系人"


@pytest.fixture
def boundary(ac_root, monkeypatch):
    scope.save({"mode": "personal", "unknown_action": "mask", "members": [
        {"id": "1"*32, "role": "self", "names": [NAME], "identifiers": {}}
    ], "unrelated": []}, "unset")
    wire = []
    def detect(request, *args, **kwargs):
        wire.append(request["text"])
        spans = []
        start = request["text"].find(UNKNOWN)
        if start >= 0:
            spans.append({"start": start, "end": start+len(UNKNOWN), "label": "private_person"})
        return {"ok": True, "sha256": hashlib.sha256(request["text"].encode()).hexdigest(), "spans": spans}
    monkeypatch.setattr(privacy, "_rpc", detect)
    return Config(capture=CaptureConfig(content_privacy_enabled=True)), wire


@pytest.mark.parametrize("connector", ["及其", "以及", "  及其", "的研究方向", "正在整理资料", "认为值得记录", "发布的最新文章", "参加了今天的讨论", " — public notes: "])
@pytest.mark.parametrize("seed_oversized", [True, False])
def test_registered_name_keeps_connector_with_or_without_old_bad_mapping(boundary, connector, seed_oversized):
    cfg, wire = boundary
    if seed_oversized:
        privacy._alias("private_person", NAME+connector)
    result = privacy.sanitize_payload(NAME+connector+"笔记", cfg)
    assert result == privacy._alias("private_person", NAME)+connector+"笔记"
    assert NAME not in wire[0] and connector in wire[0]


@pytest.mark.parametrize("suffix", ["及其笔记", "的研究方向", "正在整理资料", "表示会继续推进"])
def test_crossing_model_span_is_rechecked_without_suffix_rules(boundary, monkeypatch, suffix):
    cfg, wire = boundary
    def overwide(request, *args, **kwargs):
        text = request["text"]
        assert NAME not in text
        wire.append(text)
        if text.startswith("text: "):
            start = text.index(suffix)
            rows = [{"start": start-len(NAME), "end": start+len(suffix), "label": "private_person"}]
        else:
            assert text == suffix
            rows = []  # Independent inspection finds ordinary text.
        return {"ok": True, "sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": rows}
    monkeypatch.setattr(privacy, "_rpc", overwide)
    result = privacy.sanitize_payload(NAME+suffix, cfg)
    assert result == privacy._alias("private_person", NAME)+suffix
    assert privacy.sanitize_payload(result, cfg) == result
    assert len(wire) == 4


def test_independent_new_detection_is_not_overruled_by_a_word_allowlist(boundary, monkeypatch):
    cfg, _ = boundary
    def independent(request, *args, **kwargs):
        text = request["text"]
        start = text.index("及其")
        return {"ok": True, "sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": [
            {"start": start, "end": start+2, "label": "private_person"}]}
    monkeypatch.setattr(privacy, "_rpc", independent)
    # Independent additional PII is kept. This synthetic false-positive is
    # intentionally not 'fixed' by silently permitting a particular word.
    result = privacy.sanitize_payload(NAME+"及其笔记", cfg)
    assert "及其" not in result and NAME not in result


@pytest.mark.parametrize("mode", ["personal", "all"])
def test_old_alias_normalizes_without_revealing_names_or_rewriting_history(boundary, ac_root, mode):
    cfg, wire = boundary
    policy = scope.load()
    policy.data["mode"] = mode
    scope.save(policy.data, policy.revision)
    original = NAME+"及其"
    alias = privacy._alias("private_person", original)
    source = ac_root/"synthetic-source.txt"
    source.write_text(alias+"笔记")
    before = source.read_bytes()
    policy_before = scope._file().read_bytes()
    result = privacy.sanitize_payload(source.read_text(), cfg)
    assert result == privacy._alias("private_person", NAME)+"及其笔记"
    assert source.read_bytes() == before and scope._file().read_bytes() == policy_before
    assert scope._original(alias) == ("private_person", original)
    assert all(NAME not in text for text in wire)


def test_unknown_neighbour_remains_masked_when_connector_is_separated(boundary):
    cfg, wire = boundary
    original = NAME+"及其"+UNKNOWN
    alias = privacy._alias("private_person", original)
    first = privacy.sanitize_payload(original, cfg)
    expected = privacy._alias("private_person", NAME)+"及其"+privacy._alias("private_person", UNKNOWN)
    assert first == expected
    assert privacy.sanitize_payload(alias, cfg) == expected
    assert all(NAME not in text for text in wire)
    assert UNKNOWN in wire[0]  # Unknown ownership is inspected by the private detector.


def test_independently_cached_unknown_person_is_hidden_before_reinspection(boundary):
    cfg, wire = boundary
    privacy._alias("private_person", NAME+"和"+UNKNOWN)
    privacy._alias("private_person", UNKNOWN)
    result = privacy.sanitize_payload(NAME+"和"+UNKNOWN, cfg)
    assert NAME not in result and UNKNOWN not in result
    assert all(NAME not in text and UNKNOWN not in text for text in wire)


@pytest.mark.parametrize("prefix,suffix", [
    ("", "的研究方向"), ("有关", "正在推进的工作"),
    ("🧪 关于", "完成第 2 次校验"), ("", "负责整理 A/B 数据"),
])
def test_arbitrary_surrounding_language_is_reinspected_not_allowlisted(boundary, prefix, suffix):
    cfg, wire = boundary
    original = prefix+NAME+suffix
    old = privacy._alias("private_person", original)
    result = privacy.sanitize_payload(old, cfg)
    assert result == prefix+privacy._alias("private_person", NAME)+suffix
    assert any(prefix in text and suffix in text for text in wire)
    assert all(NAME not in text for text in wire)


def test_local_only_never_unseals_a_remainder_without_model_review(boundary):
    cfg, wire = boundary
    original = NAME+"的研究方向和"+UNKNOWN
    old = privacy._alias("private_person", original)
    assert scope.load().expand_confirmed(old) == old
    assert privacy.sanitize_payload(old, cfg, _local_only=True) == old
    assert privacy.sanitize_payload(original, cfg, _local_only=True) == old
    assert wire == []


def test_old_remainder_must_pass_full_inspection_before_return(boundary, monkeypatch):
    cfg, _ = boundary
    old = privacy._alias("private_person", NAME+"和"+UNKNOWN)
    def unavailable(request, *args, **kwargs):
        assert NAME not in request["text"]
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(privacy, "_rpc", unavailable)
    with pytest.raises(privacy.PrivacyBlocked, match="detector_unavailable"):
        privacy.sanitize_payload(old, cfg)
    assert scope._original(old)[1] == NAME+"和"+UNKNOWN


@pytest.mark.parametrize("failure", ["unavailable", "wrong_digest", "invalid_span"])
def test_secondary_boundary_review_fails_closed(boundary, monkeypatch, failure):
    cfg, _ = boundary
    calls = []
    def inspect(request, *args, **kwargs):
        text = request["text"]
        calls.append(text)
        assert NAME not in text
        if len(calls) == 1:
            start = text.index("的研究")
            return {"sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": [
                {"start": start-len(NAME), "end": len(text), "label": "private_person"}]}
        if failure == "unavailable":
            raise privacy.PrivacyBlocked("detector_unavailable")
        return {"sha256": "wrong" if failure == "wrong_digest" else hashlib.sha256(text.encode()).hexdigest(),
                "spans": [{"start": -1, "end": len(text), "label": "private_person"}]}
    monkeypatch.setattr(privacy, "_rpc", inspect)
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.sanitize_payload(NAME+"的研究方向", cfg)
    assert len(calls) == 2


def test_unknown_entity_found_by_boundary_review_stays_protected(boundary, monkeypatch):
    cfg, _ = boundary
    def inspect(request, *args, **kwargs):
        text = request["text"]
        if text.startswith("text: "):
            start = text.index("和同事")-len(NAME)
            spans = [{"start": start, "end": len(text), "label": "private_person"}]
        else:
            start = text.index(UNKNOWN)
            spans = [{"start": start, "end": start+len(UNKNOWN), "label": "private_person"}]
        return {"sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": spans}
    monkeypatch.setattr(privacy, "_rpc", inspect)
    result = privacy.sanitize_payload(NAME+"和同事"+UNKNOWN, cfg)
    assert result == privacy._alias("private_person", NAME)+"和同事"+privacy._alias("private_person", UNKNOWN)


def test_review_limit_masks_unreviewed_parts_instead_of_releasing_them():
    text = "ABoneCDtwoEFthree"
    anchors = [(0, 2), (5, 7), (10, 12)]
    calls = []
    def inspect(value):
        calls.append(value)
        return []
    result = privacy_boundaries.review_crossing_people(text, [(0, len(text), "private_person")], anchors, inspect, max_reviews=1)
    assert calls == ["one"]
    assert result == [(7, 10, "private_person"), (12, 17, "private_person")]


def test_forged_or_missing_alias_cannot_supply_a_trusted_boundary(boundary):
    policy = scope.load()
    forged = "[PRIVATE_PERSON_"+"0"*20+"]"
    assert policy.person_anchors(forged+"的研究方向", []) == []
    real = privacy._alias("private_person", NAME)
    assert policy.person_anchors(real+"的研究方向", []) == [(0, len(real))]


def test_boundary_reviews_share_the_original_request_time_budget(boundary, monkeypatch):
    cfg, _ = boundary
    clock = [0.0]
    monkeypatch.setattr(privacy.time, "monotonic", lambda: clock[0])
    def slow_primary(request, timeout, cfg=None):
        text = request["text"]
        clock[0] = 31.0
        start = text.index("的研究")
        return {"sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": [
            {"start": start-len(NAME), "end": len(text), "label": "private_person"}]}
    monkeypatch.setattr(privacy, "_rpc", slow_primary)
    with pytest.raises(privacy.PrivacyBlocked, match="inspection_timeout"):
        privacy._detect(NAME+"的研究方向", 30, cfg)


def test_encrypted_queue_does_not_ack_until_remainder_inspection_succeeds(boundary, monkeypatch, ac_root):
    cfg, _ = boundary
    original = NAME+"的研究方向和同事"+UNKNOWN
    privacy._alias("private_person", original)
    privacy_pending.stage({"timestamp": datetime.now().astimezone().isoformat(), "visible_text": original,
                           "trigger": {"bundle_id": "synthetic.app", "event_type": "focus"}}, cfg)
    written = []
    def inspect(request, *args, **kwargs):
        if request["op"] == "health":
            return {"ok": True}
        assert NAME not in request["text"]
        raise privacy.PrivacyBlocked("detector_unavailable")
    monkeypatch.setattr(privacy, "_rpc", inspect)
    assert privacy_pending.drain(cfg, lambda row: written.append(row)) == []
    assert not written and privacy_pending.stats()["count"] == 1
    privacy_pending._RETRY_AT.pop(str(ac_root), None)
    def ready(request, *args, **kwargs):
        if request["op"] == "health":
            return {"ok": True}
        text = request["text"]
        start = text.index(UNKNOWN)
        return {"sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": [
            {"start": start, "end": start+len(UNKNOWN), "label": "private_person"}]}
    monkeypatch.setattr(privacy, "_rpc", ready)
    privacy_pending.drain(cfg, lambda row: written.append(row))
    assert privacy_pending.stats()["count"] == 0 and len(written) == 1
    assert NAME not in written[0]["visible_text"] and UNKNOWN not in written[0]["visible_text"]
    assert "的研究方向和同事" in written[0]["visible_text"]


@pytest.mark.parametrize("value", [UNKNOWN+"及其", NAME[:3]+"及其"])
def test_uncertain_remainders_and_unregistered_names_are_not_released(boundary, value):
    cfg, _ = boundary
    alias = privacy._alias("private_person", value)
    assert privacy.sanitize_payload(value, cfg) == alias
    assert privacy.sanitize_payload(alias, cfg) == alias


@pytest.mark.parametrize("registered", [NAME+"及其", "及其"])
def test_registered_value_in_connector_region_always_wins(boundary, registered):
    cfg, _ = boundary
    policy = scope.load()
    policy.data["members"][0]["names"].append(registered)
    scope.save(policy.data, policy.revision)
    original = NAME+"及其"
    alias = privacy._alias("private_person", original)
    for value in (original, alias):
        result = privacy.sanitize_payload(value, cfg)
        assert privacy.ALIAS_RE.sub("", result) == ""


def test_credentials_and_non_person_spans_are_never_narrowed(boundary):
    cfg, wire = boundary
    original = NAME+"及其"
    assert privacy.sanitize_payload({"password": original}, cfg) == {"password": "[SECRET]"}
    policy = scope.load()
    for kind in ("secret", "private_address", "account_number"):
        rows = [(0, len(original), kind)]
        assert privacy_boundaries.narrow_coarse_people(rows, policy.person_anchors(original, policy.extra_spans(original))) == rows
    assert "及其" not in wire[0]


def test_normalized_filename_still_resolves_original_alias_path(boundary):
    cfg, _ = boundary
    alias = privacy._alias("private_person", NAME+"及其")
    filename = f"person-{alias}.md"
    path = files.memory_path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Synthetic record")
    result = privacy.sanitize_payload({"path": filename}, cfg)["path"]
    assert "及其" in result and NAME not in result
    assert privacy.resolve_memory_path(result) == filename
    assert path.read_text() == "Synthetic record"


def test_normalized_dictionary_keys_fail_closed_on_collision(boundary):
    cfg, _ = boundary
    old = privacy._alias("private_person", NAME+"及其")
    new = privacy._alias("private_person", NAME)+"及其"
    with pytest.raises(privacy.PrivacyBlocked, match="unsupported_payload"):
        privacy.sanitize_payload({old: "first", new: "second"}, cfg)


def test_alias_messages_never_restore_the_registered_identity(boundary):
    cfg, wire = boundary
    old = privacy._alias("private_person", NAME+"及其")
    result = privacy.sanitize_messages([{"role": "user", "content": old+"笔记"}], cfg)
    assert result[0]["content"] == privacy._alias("private_person", NAME)+"及其笔记"
    assert all(NAME not in text for text in wire)
