from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
from types import SimpleNamespace

import pytest
from mcp.server import MCPServer
from starlette.testclient import TestClient

from openchronicle import content_privacy as privacy
from openchronicle import paths, privacy_console
from openchronicle import privacy_scope as scope
from openchronicle.config import CaptureConfig, Config
from openchronicle.writer import llm

SELF = "Synthetic Alice Self"
FAMILY = "Synthetic Nora Family"
OTHER = "Synthetic Pat Other"
UNKNOWN = "Synthetic Unknown Person"


def household():
    return {"mode": "personal", "unknown_action": "mask", "members": [
        {"id": "1"*32, "role": "self", "names": [SELF], "identifiers": {"private_phone": ["+86 13800138000"], "private_email": ["self@example.invalid"]}},
        {"id": "2"*32, "role": "family", "names": [FAMILY], "identifiers": {"account_number": ["110101199001011234"]}},
    ], "unrelated": [OTHER, "other@example.invalid"]}


@pytest.fixture
def scoped(ac_root, monkeypatch):
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True))
    paths.config_file().write_text("[capture]\ncontent_privacy_enabled=true\n")
    calls = []
    def detect(request, timeout, cfg=None):
        text = request["text"]
        calls.append(text)
        spans = []
        for person in (SELF, FAMILY, OTHER, UNKNOWN):
            start = text.find(person)
            if start >= 0:
                spans.append({"start": start, "end": start+len(person), "label": "private_person"})
        return {"ok": True, "sha256": hashlib.sha256(text.encode()).hexdigest(), "spans": spans}
    monkeypatch.setattr(privacy, "_rpc", detect)
    yield cfg, calls


def test_household_protected_unrelated_preserved_unknown_still_hidden(scoped):
    cfg, calls = scoped
    scope.save(household(), "unset")
    raw = f"{SELF}; {FAMILY}; {OTHER}; {UNKNOWN}; self@example.invalid; other@example.invalid; 138-0013-8000"
    safe = privacy.sanitize_payload(raw, cfg)
    for value in (SELF, FAMILY, UNKNOWN, "self@example.invalid", "138-0013-8000"):
        assert value not in safe
    assert OTHER in safe and "other@example.invalid" in safe
    assert SELF not in calls[0] and FAMILY not in calls[0] and "138" not in calls[0]
    stored = scope._file()
    assert stored.stat().st_mode & 0o077 == 0
    for value in (SELF, FAMILY, OTHER, "self@example.invalid"):
        assert value.encode() not in stored.read_bytes()
        assert value not in json.dumps(scope.load().metadata())


def test_registry_masks_household_even_when_model_misses_them(scoped, monkeypatch):
    cfg, calls = scoped
    scope.save(household(), "unset")
    def no_entities(request, *_):
        calls.append(request["text"])
        return {"ok": True, "sha256": hashlib.sha256(request["text"].encode()).hexdigest(), "spans": []}
    monkeypatch.setattr(privacy, "_rpc", no_entities)
    value = "SYNTHETIC ALICE SELF · １３８００１３８０００ · 110101199001011234"
    safe = privacy.sanitize_payload(value, cfg)
    assert "ALICE" not in safe and "１３８" not in safe and "110101199001011234" not in safe
    assert "ALICE" not in calls[0] and "１３８" not in calls[0] and "110101199001011234" not in calls[0]


def test_all_mode_preserves_previous_blanket_policy(scoped):
    cfg, _ = scoped
    policy = household()
    policy["mode"] = "all"
    scope.save(policy, "unset")
    assert OTHER not in privacy.sanitize_payload(OTHER, cfg)


def test_full_registered_name_inside_oversized_candidate_is_protected(scoped, monkeypatch):
    cfg, _ = scoped
    policy = household()
    name = "合成王海宁"
    policy["members"][0]["names"] = [name]
    revision = scope.save(policy, "unset")["revision"]
    candidate = name + "及其"
    def zero_spans(request, *args, **kwargs):
        assert name not in request["text"]
        return {"ok": True, "sha256": hashlib.sha256(request["text"].encode()).hexdigest(), "spans": []}
    monkeypatch.setattr(privacy, "_rpc", zero_spans)
    safe = privacy.sanitize_payload(candidate, cfg)
    assert name not in safe and safe.endswith("及其")
    alias = privacy._alias("private_person", candidate)
    assert scope.load().protected_literal(candidate)
    assert scope.reveal(alias, revision)["protected"] is True
    assert alias not in {row["alias"] for row in scope.pending()["items"]}
    with pytest.raises(scope.ScopeError, match="scope_protected_conflict"):
        scope.confirm(alias, revision, "unrelated")
    assert scope.load().revision == revision


def test_contained_household_name_overrides_old_unrelated_confirmation(scoped):
    policy = household()
    candidate = "备注："+SELF+" and notes"
    policy["unrelated"].append(candidate)
    scope.save(policy, "unset")
    alias = privacy._alias("private_person", candidate)
    saved = scope.load()
    assert saved.protected_literal(candidate)
    assert not saved.unrelated_literal(candidate)
    assert saved.expand_confirmed(alias) == alias


def test_explicit_household_and_credentials_override_unrelated(scoped):
    cfg, _ = scoped
    policy = household()
    policy["unrelated"] += [SELF, "13800138000"]
    scope.save(policy, "unset")
    safe = privacy.sanitize_payload({"text": f"{SELF} 13800138000 other@example.invalid", "password": "other@example.invalid"}, cfg)
    assert SELF not in safe["text"] and "13800138000" not in safe["text"]
    assert "other@example.invalid" not in str(safe) and safe["password"] == "[SECRET]"
    with pytest.raises(scope.ScopeError, match="scope_no_credentials"):
        scope.save({**policy, "unrelated": ["sk-"+"SYNTHETIC_KEY_"*5]}, scope.load().revision)


def test_no_household_inference_from_unlisted_or_first_person_text(scoped):
    cfg, _ = scoped
    scope.save(household(), "unset")
    safe = privacy.sanitize_payload(f'A quote says: "I am {UNKNOWN}."', cfg)
    assert UNKNOWN not in safe


def test_confirmation_retains_only_that_value_and_can_be_reclassified(scoped):
    cfg, _ = scoped
    metadata = scope.save(household(), "unset")
    alias = privacy._alias("private_person", UNKNOWN)
    pending = scope.pending()
    assert any(x["alias"] == alias for x in pending["items"])
    assert UNKNOWN not in json.dumps(pending)
    scope.confirm(alias, metadata["revision"], "unrelated")
    assert UNKNOWN in privacy.sanitize_payload(UNKNOWN, cfg)
    scope.confirm(alias, scope.load().revision, "member", "2"*32)
    assert UNKNOWN not in privacy.sanitize_payload(UNKNOWN, cfg)
    with pytest.raises(scope.ScopeError, match="scope_protected_conflict"):
        scope.confirm(alias, scope.load().revision, "unrelated")


def test_missing_or_corrupt_config_blocks_before_model(scoped):
    cfg, calls = scoped
    scope.save(household(), "unset")
    scope._file().unlink()
    with pytest.raises(privacy.PrivacyBlocked) as exc:
        privacy.sanitize_payload(OTHER, cfg)
    assert exc.value.code == "scope_unavailable" and calls == []
    scope._file().write_bytes(b"corrupt encrypted data")
    os.chmod(scope._file(), 0o600)
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.sanitize_payload(OTHER, cfg)


def test_changed_policy_rejects_stale_writes_and_inflight_results(scoped, monkeypatch):
    cfg, _ = scoped
    first = scope.save(household(), "unset")
    with pytest.raises(scope.ScopeError, match="scope_changed"):
        scope.save(household(), "unset")
    def change_while_detecting(request, *_):
        scope.save(household(), first["revision"])
        return {"ok": True, "sha256": hashlib.sha256(request["text"].encode()).hexdigest(), "spans": []}
    monkeypatch.setattr(privacy, "_rpc", change_while_detecting)
    with pytest.raises(privacy.PrivacyBlocked) as exc:
        privacy.sanitize_payload("synthetic harmless message", cfg)
    assert exc.value.code == "scope_changed"


def test_capture_receipt_is_rechecked_after_ownership_changes(scoped):
    cfg, _ = scoped
    scope.save(household(), "unset")
    original = privacy.sanitize_capture({"visible_text": OTHER, "timestamp": "2026-10-09T17:00:00+08:00"}, cfg)
    assert original["visible_text"] == OTHER
    data = scope.load().data
    data["members"][1]["names"].append(OTHER)
    scope.save(data, scope.load().revision)
    refreshed = privacy.sanitize_capture(original, cfg)
    assert OTHER not in refreshed["visible_text"] and original["visible_text"] == OTHER
    assert "_scope_revision" not in json.dumps(refreshed)


def test_scope_validation_and_private_permissions(scoped):
    bad = household()
    bad["unknown_action"] = "allow"
    with pytest.raises(scope.ScopeError, match="scope_invalid"):
        scope.save(bad, "unset")
    bad = household()
    bad["members"] = bad["members"][1:]
    with pytest.raises(scope.ScopeError, match="scope_self_required"):
        scope.save(bad, "unset")
    scope.save(household(), "unset")
    scope._file().chmod(0o644)
    with pytest.raises(privacy.PrivacyBlocked):
        scope.load()
    scope._file().chmod(0o600)
    assert stat.S_IMODE(scope._file().stat().st_mode) == 0o600


def test_only_explicit_unrelated_aliases_restore_for_later_processing(scoped):
    cfg, _ = scoped
    old = privacy._alias("private_person", OTHER)
    protected = privacy._alias("private_person", SELF)
    unknown = privacy._alias("private_person", UNKNOWN)
    scope.save(household(), "unset")
    source = {"body": f"{old}; {protected}; {unknown}; [SECRET]"}
    result = privacy.sanitize_payload(source, cfg)
    assert OTHER in result["body"] and old not in result["body"]
    assert protected in result["body"] and unknown in result["body"] and "[SECRET]" in result["body"]
    assert source["body"].startswith(old)


def test_scope_console_requires_local_review_before_confirmation(scoped):
    cfg, _ = scoped
    server = MCPServer("scope-test")
    privacy_console.register(server, cfg)
    app = server.streamable_http_app(stateless_http=True)
    alias = privacy._alias("private_person", OTHER)
    with TestClient(app, base_url=privacy_console.origin(cfg), client=("127.0.0.1", 9999)) as client:
        assert client.get("/privacy/api/scope").status_code == 401
        grant = privacy_console.open_url(cfg).split("#grant=", 1)[1]
        login = client.post("/privacy/api/login", json={"grant": grant}, headers={"Origin": privacy_console.origin(cfg)})
        headers = {"Origin": privacy_console.origin(cfg), "X-OC-CSRF": login.json()["csrf"]}
        assert client.post("/privacy/api/scope/edit", json={}).status_code == 403
        policy = household()
        policy["unrelated"] = []
        saved = client.post("/privacy/api/scope/save", json={"policy": policy, "revision": "unset"}, headers=headers)
        assert saved.status_code == 200
        assert SELF not in saved.text and FAMILY not in saved.text
        revision = saved.json()["revision"]
        pending = client.get("/privacy/api/scope/pending")
        assert pending.status_code == 200 and OTHER not in pending.text
        body = {"alias": alias, "revision": revision, "proof": "", "action": "unrelated", "member_id": ""}
        assert client.post("/privacy/api/scope/confirm", json=body, headers=headers).status_code == 403
        shown = client.post("/privacy/api/scope/reveal", json={"alias": alias, "revision": revision}, headers=headers)
        assert shown.status_code == 200 and shown.json()["value"] == OTHER
        assert shown.headers["cache-control"] == "no-store"
        body["proof"] = shown.json()["proof"]
        assert client.post("/privacy/api/scope/confirm", json=body, headers={**headers, "Origin": "https://outside.invalid"}).status_code == 403
        confirmed = client.post("/privacy/api/scope/confirm", json=body, headers=headers)
        assert confirmed.status_code == 200 and confirmed.json()["unrelated_count"] == 1
        assert client.post("/privacy/api/scope/confirm", json=body, headers=headers).status_code == 409
        assert OTHER not in client.get("/privacy/api/operations").text
        client.cookies.clear()
        login = client.post("/privacy/api/login", json={"grant": privacy_console.open_url(cfg).split("#grant=", 1)[1]}, headers={"Origin": privacy_console.origin(cfg)})
        headers["X-OC-CSRF"] = login.json()["csrf"]
        assert client.post("/privacy/api/scope/confirm", json=body, headers=headers).status_code == 403


def test_policy_payload_is_not_echoed_on_errors(scoped):
    cfg, _ = scoped
    server = MCPServer("scope-errors")
    privacy_console.register(server, cfg)
    with TestClient(server.streamable_http_app(stateless_http=True), base_url=privacy_console.origin(cfg), client=("127.0.0.1", 9988)) as client:
        grant = privacy_console.open_url(cfg).split("#grant=", 1)[1]
        login = client.post("/privacy/api/login", json={"grant": grant}, headers={"Origin": privacy_console.origin(cfg)})
        headers = {"Origin": privacy_console.origin(cfg), "X-OC-CSRF": login.json()["csrf"]}
        invalid = copy.deepcopy(household())
        invalid["members"][0]["names"] = ["SYNTHETIC_PRIVATE_INVALID\nVALUE"]
        result = client.post("/privacy/api/scope/save", json={"policy": invalid, "revision": "unset"}, headers=headers)
        assert result.status_code == 400 and "SYNTHETIC_PRIVATE_INVALID" not in result.text


def test_llm_boundary_receives_unrelated_information_but_not_household(scoped, monkeypatch):
    cfg, _ = scoped
    scope.save(household(), "unset")
    old_other = privacy._alias("private_person", OTHER)
    sent = []
    def completion(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=f"{SELF}; {FAMILY}; {OTHER}; {UNKNOWN}", tool_calls=None))])
    monkeypatch.delenv("OPENCHRONICLE_LLM_MOCK", raising=False)
    monkeypatch.setattr("litellm.completion", completion)
    response = llm.call_llm(cfg, "timeline", messages=[{"role": "user", "content": f"{SELF}; {FAMILY}; {old_other}; {UNKNOWN}"}])
    wire = json.dumps(sent)
    assert OTHER in wire and SELF not in wire and FAMILY not in wire and UNKNOWN not in wire
    text = response.choices[0].message.content
    assert OTHER in text and SELF not in text and FAMILY not in text and UNKNOWN not in text


def test_policy_change_between_messages_rejects_the_whole_batch(scoped, monkeypatch):
    cfg, _ = scoped
    scope.save(household(), "unset")
    original = privacy.sanitize_payload
    calls = 0
    def sanitize_then_change(value, cfg):
        nonlocal calls
        result = original(value, cfg)
        calls += 1
        if calls == 1:
            scope.save(household(), scope.load().revision)
        return result
    monkeypatch.setattr(privacy, "sanitize_payload", sanitize_then_change)
    with pytest.raises(privacy.PrivacyBlocked) as exc:
        privacy.sanitize_messages([{"role": "system", "content": OTHER}, {"role": "user", "content": SELF}], cfg)
    assert exc.value.code == "scope_changed"


def test_last_dispatch_check_refuses_prepared_old_policy_messages(scoped, monkeypatch):
    cfg, _ = scoped
    scope.save(household(), "unset")
    def update_during_preparation(*_):
        scope.save(household(), scope.load().revision)
        return None
    monkeypatch.delenv("OPENCHRONICLE_LLM_MOCK", raising=False)
    monkeypatch.setattr(llm, "resolve_api_key", update_during_preparation)
    monkeypatch.setattr("litellm.completion", lambda **kw: pytest.fail("old-policy request must not leave the Mac"))
    with pytest.raises(privacy.PrivacyBlocked) as exc:
        llm.call_llm(cfg, "timeline", messages=[{"role": "user", "content": OTHER}])
    assert exc.value.code == "scope_changed"
