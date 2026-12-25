from __future__ import annotations

import json

import pytest
from mcp.server import MCPServer
from starlette.testclient import TestClient

from openchronicle import content_privacy as privacy
from openchronicle import privacy_console
from openchronicle import privacy_scope as scope
from openchronicle import privacy_scope_search as discovery
from openchronicle.config import CaptureConfig, Config


def register():
    return scope.save({"mode": "personal", "unknown_action": "mask", "members": [
        {"id": "1"*32, "role": "self", "names": ["合成王海宁"], "identifiers": {
            "private_phone": ["13800138000"], "private_email": ["synthetic-self@example.invalid"]}}
    ], "unrelated": ["合成无关作者"]}, "unset")


def test_searches_older_values_beyond_recent_page_without_echoing_or_mutating(ac_root, monkeypatch):
    monkeypatch.setattr(privacy, "_rpc", lambda *a, **k: pytest.fail("Search cannot call a model"))
    alias = privacy._alias("private_person", "Synthetic Ａlice Older")
    for index in range(120):
        privacy._alias("private_person", f"Synthetic Newer {index}")
    database = ac_root / "private/content-privacy/aliases.sqlite3"
    before = database.read_bytes()
    found = discovery.search(query="alice", view="all")
    assert [item["alias"] for item in found["items"]] == [alias]
    assert found["total"] == 1 and found["next"] is None
    assert "alice" not in json.dumps(found).lower()
    assert before == database.read_bytes()
    assert scope.load().revision == "unset"


def test_related_hints_do_not_assign_ownership_or_allow_unknown(ac_root):
    register()
    known = privacy._alias("private_person", "合成王海宁")
    similar = privacy._alias("private_person", "王海宁")
    unknown = privacy._alias("private_person", "合成陌生人")
    privacy._alias("private_person", "王")  # Surname alone is too weak.
    privacy._alias("private_person", "合成无关作者")
    before = scope._file().read_bytes()
    result = discovery.search()
    assert [row["alias"] for row in result["items"]] == [known, similar]
    assert [row["status"] for row in result["items"]] == ["protected", "related"]
    assert result["items"][1]["suggested_member_id"] == "1"*32
    assert before == scope._file().read_bytes()
    policy = scope.load()
    assert not policy.protected_literal("王海宁") and not policy.unrelated_literal("王海宁")
    assert unknown in [row["alias"] for row in discovery.search(view="pending")["items"]]
    assert len(discovery.search(view="unrelated")["items"]) == 1
    assert len(discovery.search(view="protected")["items"]) == 1


def test_full_search_finds_misclassified_values_and_formatted_numbers(ac_root):
    register()
    phone = privacy._alias("private_phone", "+86 138-0013-8000")
    wrong = privacy._alias("private_address", "合成王海宁")
    assert discovery.search(query="８０００", view="all")["items"][0]["alias"] == phone
    found = discovery.search(query="海宁", view="all")
    assert [row["alias"] for row in found["items"]] == [wrong]
    assert found["items"][0]["status"] == "protected"
    assert discovery.search(query="海宁", label="private_person", view="all")["total"] == 0


def test_oversized_candidate_is_protected_in_every_discovery_view(ac_root):
    register()
    candidate = "合成王海宁及其"
    alias = privacy._alias("private_person", candidate)
    before = scope._file().read_bytes()
    for view in ("all", "related", "protected"):
        row = discovery.search(query="海宁", view=view)["items"][0]
        assert row["alias"] == alias and row["status"] == "protected"
        assert row["reason"] == "contains_registered"
        assert candidate not in json.dumps(row)
    assert discovery.search(view="pending")["total"] == 0
    assert scope._file().read_bytes() == before


@pytest.mark.parametrize(("value", "expected"), [
    ("合成王海宁及其", True),
    ("关于合成王海宁的笔记", True),
    ("合成 王海宁及其", True),
    ("合成王海", False),
    ("合成王", False),
    ("电话：+86 138-0013-8000", True),
    ("913800138000", False),
    ("138001380009", False),
    ("From Ａｌｉｃｅ Smith", True),
    ("Malice", False),
    ("Alice123", False),
])
def test_containment_uses_masking_boundaries_not_arbitrary_substrings(ac_root, value, expected):
    register()
    saved = scope.load()
    saved.data["members"][0]["names"].append("Alice")
    scope.save(saved.data, saved.revision)
    assert bool(scope.load().extra_spans(value)) is expected
    assert scope.load().protected_literal(value) is expected
    privacy._alias("private_person", value)
    row = discovery.search(view="all")["items"][0]
    assert (row["status"] == "protected") is expected


def test_no_members_starts_with_setup_not_an_unfiltered_queue(ac_root, monkeypatch):
    privacy._alias("private_person", "合成普通词")
    monkeypatch.setattr(scope, "_decode_original", lambda *a: pytest.fail("No setup: no scan"))
    assert discovery.search()["needs_setup"] is True
    assert discovery.search()["items"] == []


def test_pagination_snapshot_excludes_new_aliases_and_filters_whole_vault(ac_root):
    for index in range(45):
        privacy._alias("private_person", f"Synthetic Person {index}")
    first = discovery.search(view="all")
    new = privacy._alias("private_person", "Synthetic Person New")
    second = discovery.search(view="all", offset=first["next"], snapshot=first["snapshot"])
    third = discovery.search(view="all", offset=second["next"], snapshot=first["snapshot"])
    rows = first["items"]+second["items"]+third["items"]
    assert len({row["alias"] for row in rows}) == 45
    assert new not in {row["alias"] for row in rows}
    assert third["next"] is None and third["total"] == 45
    assert discovery.search(view="all")["total"] == 46


def test_corrupt_or_credential_values_are_never_searchable(ac_root):
    secret = "sk-"+"SYNTHETIC_KEY_"*5
    privacy._alias("private_person", secret)
    alias = privacy._alias("private_person", "Synthetic corrupt")
    conn, _, _ = privacy._vault()
    with conn:
        conn.execute("UPDATE aliases SET value=? WHERE alias=?", (b"invalid", alias))
    conn.close()
    result = discovery.search(view="all")
    assert result["total"] == 0 and result["skipped"] == 2
    assert secret not in json.dumps(result)


@pytest.mark.parametrize("arguments", [
    {"query": "x"*101}, {"query": []}, {"query": "SYNTHETIC\nPRIVATE"},
    {"query": "\u200b"}, {"label": "secret"}, {"view": "unknown"},
    {"offset": True}, {"offset": -1}, {"snapshot": 2**64},
])
def test_rejects_invalid_search_inputs(ac_root, arguments):
    with pytest.raises(scope.ScopeError, match="scope_invalid"):
        discovery.search(**arguments)


def test_policy_change_during_scan_rejects_stale_result(ac_root, monkeypatch):
    register()
    privacy._alias("private_person", "合成王海宁")
    decode = scope._decode_original
    def changed(*args):
        policy = scope.load()
        scope.save(policy.data, policy.revision)
        return decode(*args)
    monkeypatch.setattr(scope, "_decode_original", changed)
    with pytest.raises(scope.ScopeError, match="scope_changed"):
        discovery.search()


def test_local_search_is_post_only_authenticated_csrf_bound_and_metadata_only(ac_root):
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True))
    alias = privacy._alias("private_person", "SYNTHETIC PRIVATE SEARCH")
    server = MCPServer("scope-search-test")
    privacy_console.register(server, cfg)
    with TestClient(server.streamable_http_app(stateless_http=True), base_url=privacy_console.origin(cfg), client=("127.0.0.1", 9888)) as client:
        path = "/privacy/api/scope/search"
        body = dict(query="PRIVATE SEARCH", label="all", view="all", offset=0, snapshot=0)
        assert client.post(path, json=body).status_code in {401, 403}
        grant = privacy_console.open_url(cfg).split("#grant=", 1)[1]
        login = client.post("/privacy/api/login", json={"grant": grant}, headers={"Origin": privacy_console.origin(cfg)})
        headers = {"Origin": privacy_console.origin(cfg), "X-OC-CSRF": login.json()["csrf"]}
        assert client.post(path, json=body).status_code == 403
        assert client.post(path, json=body, headers={**headers, "Origin": "https://outside.invalid"}).status_code == 403
        assert client.get(path).status_code == 405
        found = client.post(path, json=body, headers=headers)
        assert found.status_code == 200 and found.json()["items"][0]["alias"] == alias
        assert found.headers["cache-control"] == "no-store"
        assert "PRIVATE SEARCH" not in found.text
        assert "PRIVATE SEARCH" not in client.get("/privacy/api/operations").text
        invalid = client.post(path, json={**body, "query": "PRIVATE SEARCH\n"}, headers=headers)
        assert invalid.status_code == 400 and "PRIVATE SEARCH" not in invalid.text
