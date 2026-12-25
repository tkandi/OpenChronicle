from __future__ import annotations

import json

import pytest

from openchronicle import privacy_audit as audit
from openchronicle.capture import privacy
from openchronicle.config import CaptureConfig
from openchronicle.content_privacy import PrivacyBlocked


def test_metadata_never_stores_original_values_or_error_text(ac_root):
    secret = "SYNTHETIC_PRIVATE_TEXT_DO_NOT_STORE"
    with pytest.raises(PrivacyBlocked), audit.scope(secret, secret), audit.check():
        audit.annotate(chars=100, labels={"private_person": 2, secret: 99}, secret=secret)
        raise PrivacyBlocked("detector_busy")
    result = audit.history()
    assert result["available"] and result["total"] == 1
    row = result["items"][0]
    assert row["source"] == row["stage"] == "other"
    assert row["labels"] == {"private_person": 2} and row["result"] == "detector_busy"
    assert secret not in json.dumps(result)
    for path in (ac_root / "private/content-privacy").glob("requests.sqlite3*"):
        assert secret.encode() not in path.read_bytes()


def test_summary_separates_local_rules_and_model_requests(ac_root):
    with audit.scope("capture", "prefilter") as trace, audit.check(local_only=True):
        audit.annotate(chars=200, labels={"secret": 1})
    with audit.scope("capture", "storage", trace_id=trace), audit.check():
        audit.annotate(chars=180, server_ms=12.5, cache_hit=True, labels={"private_person": 1})
    stats = audit.summary()
    assert stats["requests"] == stats["rule_checks"] == stats["cache_hits"] == 1
    assert stats["characters"] == 180 and stats["stores_content"] is False
    assert stats["labels"] == {"secret": 1, "private_person": 1}
    rows = audit.history()["items"]
    assert rows[0]["trace_id"] == rows[1]["trace_id"]


def test_audit_storage_failure_does_not_change_privacy_outcome(ac_root, monkeypatch):
    def failed():
        raise OSError("private error details")
    monkeypatch.setattr(audit, "_connect", failed)
    with audit.check():
        audit.annotate(chars=10)
    with pytest.raises(PrivacyBlocked, match="inspection_failed"), audit.check():
        raise PrivacyBlocked()
    assert audit.summary()["available"] is False


def test_console_is_excluded_from_capture_even_without_user_rules():
    cfg = CaptureConfig()
    assert privacy.capture_denylist_reason(cfg, {"window_meta": {"title": "OpenChronicle 隐私控制台 — Browser"}}) == "privacy_console"
